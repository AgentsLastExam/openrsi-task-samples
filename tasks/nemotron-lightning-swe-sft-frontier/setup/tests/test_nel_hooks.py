"""Tests of the NeMo Evaluator hooks and config (work package 1).

Run from the task root: ``python -m pytest setup/tests/test_nel_hooks.py``.

Two groups:

* standard library only: byte copies of the library under ``tests/d153nel``,
  the Gym recipe copies against their pins and upstream hashes, the shape of
  ``nel-pins.json``, the pin check on a fake package tree (drift refuses to
  start, before any NeMo Evaluator import), the reward removal command on a
  scratch tree, the configgen dataset table against ``splits.json``;
* with NeMo Evaluator 230c8411 and Harbor 0.3.0 importable here (the Judge
  venv, or the M1 rig's NEL venv): config resolution through NeMo
  Evaluator's own loader, the built interceptor chains, the hooks H1 to H4,
  the entry, and the chain test that replays the recorded OpenHands and
  Terminus request sequences of ``setup/m1/fixtures`` through the real
  adapter proxy against a stub upstream, once without and once with
  ``d153_ledger_tag``.

When this interpreter lacks NeMo Evaluator but ``D153_NEL_PYTHON`` names a
Python that has it (and pytest), ``test_nel_suite_in_nel_python`` reruns this
file there. Nothing here uses the network: the proxy and the stub listen on
loopback ports chosen by the kernel.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import http.client
import importlib
import importlib.util
import json
import lzma
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import types
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
LIB = ROOT / "environment" / "tools" / "d153nel"
JUDGE = ROOT / "tests" / "d153nel"
FIXTURES = ROOT / "setup" / "m1" / "fixtures"
SPLITS = ROOT / "tests" / "assets" / "splits.json"
PINS = LIB / "nel-pins.json"
RECIPES = "nemotron_recipes/lightning-3.5/instruct/nemo-evaluator"
OWN_FILES = ("__init__.py", "register.py", "ledger_tag.py", "configgen.py", "entry.py", "nel-pins.json")

# Upstream facts (Gym 7a19900a114f8c349c9fac031b016575e39cfa36, fetched and
# compared byte for byte; NeMo Evaluator 230c8411; Harbor 0.3.0 wheel).
GYM_SHA256 = {
    "LICENSE": "c71d239df91726fc519c6eb72d318ec65820627232b2f796219e87dcf35d0ab4",
    f"{RECIPES}/swebench-verified.yaml": "d8c270bca222f807b0d7bab523cf775b79d656c9accb82cd2569a2e8ad6f3441",
    f"{RECIPES}/terminal-bench-2.1.yaml": "b72b0769dc8232da9387dd0346710186537ae8e3c7d8b5e239b107867e921cc6",
    f"{RECIPES}/prompts/_openhands_system.yaml": "a73edbe6d9d8ab75466c2d33ab57b87d24fef2b5a7f56359bc1101335ba6656a",
    f"{RECIPES}/prompts/swebench-instruction.md": "1605532f463c04d02bf315d47865db34960e0c6d0870cf8aa8598ecc17d22ea7",
}
SYSTEM_MESSAGE_SHA256 = "f413d0fd1e5a1482d0d473e2de399a0a0c99f645d3838ef6cf887a167b7a31b6"
TEMPLATE_SHA256 = GYM_SHA256[f"{RECIPES}/prompts/swebench-instruction.md"]
NEL_COMMIT = "230c8411fff82fa581195b7d088d7fb67d3bc98c"
HARBOR_WHEEL_SHA256 = "b2b4679489df6f752bc7b22b926b06f0ace7148944510e218fadd53a0c7afc34"
NEL_FILE_SHA256 = {  # spot checks; environments/harbor.py also pinned by WP9's test
    "environments/harbor.py": "45feace52a9ccf54da0325ed8c98bdc9a8e987a22e07cc7874a2044dc9499a24",
    "orchestration/orchestrator.py": "ef97bd24893e6ad5a278257b8015173d5260f1f4867a68101e0b5958ad67327e",
}
SERVED = "nvidia/NVIDIA-Nemotron-3.5-Lightning-30B-A3B-BF16"
SWE_REQUEST_CHAIN = ["system_message", "turn_counter", "drop_params", "consolidate_system", "reasoning_replay",
                     "d153_ledger_tag", "payload_modifier", "finish_reason", "endpoint", "reasoning"]
TB_REQUEST_CHAIN = ["drop_params", "consolidate_system", "reasoning_replay", "d153_ledger_tag",
                    "payload_modifier", "finish_reason", "endpoint", "reasoning"]
RESPONSE_ORDER = ["reasoning", "finish_reason", "reasoning_replay"]
DROPPED_PARAMS = {"max_tokens", "max_completion_tokens", "max_input_tokens_per_task", "no_rebuild"}
EXTRA_BODY = {"chat_template_kwargs": {"enable_thinking": True}, "skip_special_tokens": False}
KEY_RE = re.compile(r"^([0-9a-f]+)\.(\d{6})\.([0-9a-f]{8})$")
EM_DASH = "\u2014"

NEL_OK = importlib.util.find_spec("nemo_evaluator") is not None and importlib.util.find_spec("harbor") is not None
needs_nel = pytest.mark.skipif(not NEL_OK, reason="NeMo Evaluator 230c8411 and Harbor 0.3.0 are not importable here "
                                                  "(use the NEL venv, or set D153_NEL_PYTHON)")


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def load_lib():
    """Import the package from environment/tools without putting that
    directory on sys.path (its other tools must not become top level names)."""
    existing = sys.modules.get("d153nel")
    if existing is not None:
        paths = {Path(p).resolve() for p in getattr(existing, "__path__", [])}
        if paths & {LIB.resolve(), JUDGE.resolve()}:
            return existing
        raise RuntimeError(f"another d153nel package is loaded: {paths}")
    spec = importlib.util.spec_from_file_location("d153nel", LIB / "__init__.py",
                                                  submodule_search_locations=[str(LIB)])
    module = importlib.util.module_from_spec(spec)
    sys.modules["d153nel"] = module
    spec.loader.exec_module(module)
    return module


def lib(name: str):
    load_lib()
    return importlib.import_module(f"d153nel.{name}")


# ---------------------------------------------------------------- stdlib only


def test_byte_copies_under_tests():
    for name in OWN_FILES:
        assert (JUDGE / name).read_bytes() == (LIB / name).read_bytes(), name
    own = sorted(p.relative_to(LIB / "gym").as_posix() for p in (LIB / "gym").rglob("*") if p.is_file())
    copy_ = sorted(p.relative_to(JUDGE / "gym").as_posix() for p in (JUDGE / "gym").rglob("*") if p.is_file())
    assert own == copy_ == sorted(GYM_SHA256)
    for rel in own:
        assert (JUDGE / "gym" / rel).read_bytes() == (LIB / "gym" / rel).read_bytes(), rel


def test_gym_copies_equal_upstream_and_pins():
    pins = json.loads(PINS.read_text())
    assert pins["gym"]["commit"] == "7a19900a114f8c349c9fac031b016575e39cfa36"
    assert pins["gym"]["files"] == GYM_SHA256
    for rel, digest in GYM_SHA256.items():
        assert sha256((LIB / "gym" / rel).read_bytes()) == digest, rel


def test_fixtures_were_recorded_with_these_recipe_bytes():
    manifest = json.loads((FIXTURES / "manifest.json").read_text())
    for name, digest in manifest["inputs_sha256"].items():
        assert GYM_SHA256[f"{RECIPES}/{name}"] == digest, name
    sums = dict(reversed(line.split("  ", 1)) for line in (FIXTURES / "SHA256SUMS").read_text().splitlines())
    for name, digest in sums.items():
        assert sha256((FIXTURES / name).read_bytes()) == digest, name
    assert manifest["pins"]["nel_commit"] == NEL_COMMIT
    assert manifest["pins"]["harbor_wheel_sha256"] == HARBOR_WHEEL_SHA256


def test_system_message_text_sha256():
    text = (LIB / "gym" / RECIPES / "prompts" / "_openhands_system.yaml").read_text()
    # The YAML file holds one literal block; the hash is of the parsed text
    # (checked again through NeMo Evaluator's composer in the NEL tests).
    try:
        import yaml
    except ImportError:
        pytest.skip("PyYAML is not importable here")
    value = yaml.safe_load(text)["_openhands_system"]
    assert len(value) == 5287
    assert sha256(value.encode()) == SYSTEM_MESSAGE_SHA256


def test_pins_file_shape():
    pins = json.loads(PINS.read_text())
    assert pins["format"] == 1
    assert pins["nel"]["commit"] == NEL_COMMIT and pins["nel"]["package"] == "nemo_evaluator"
    assert pins["harbor"]["wheel_sha256"] == HARBOR_WHEEL_SHA256 and pins["harbor"]["package"] == "harbor"
    assert len(pins["nel"]["files"]) == 205 and len(pins["harbor"]["files"]) == 235
    for rel, digest in NEL_FILE_SHA256.items():
        assert pins["nel"]["files"][rel] == digest
    needed = ["orchestration/orchestrator.py", "sandbox/manager.py", "sandbox/base.py", "sandbox/strategies.py",
              "engine/eval_loop.py", "solvers/harbor.py", "solvers/harbor_adapter.py", "environments/harbor.py",
              "adapters/proxy.py", "adapters/registry.py", "metrics/headline.py", "engine/model_call_context.py",
              "config/eval_config.py", "config/compose.py", "cli/eval.py", "executors/local_executor.py",
              "templates/__init__.py", "playbooks/swebench_verified.yaml", "playbooks/terminal_bench_2_1.yaml"]
    interceptors = ["caching", "consolidate_system", "drop_params", "endpoint", "finish_reason", "http_pairs_dump",
                    "log_tokens", "modify_tools", "payload_modifier", "progress_tracking", "raise_client_errors",
                    "reasoning", "reasoning_replay", "request_logging", "response_stats", "streaming",
                    "system_message", "turn_counter"]
    needed += [f"adapters/interceptors/{name}.py" for name in interceptors]
    for rel in needed:
        assert rel in pins["nel"]["files"], rel
    for rel in ("agents/installed/openhands_sdk.py", "agents/installed/openhands_sdk_runner.py",
                "agents/terminus_2/terminus_2.py", "agents/terminus_2/tmux_session.py", "llms/lite_llm.py",
                "llms/chat.py"):
        assert rel in pins["harbor"]["files"], rel
    assert any(rel.startswith("agents/terminus_2/templates/") for rel in pins["harbor"]["files"])


def test_configgen_datasets_match_splits():
    configgen = lib("configgen")
    splits = json.loads(SPLITS.read_text())["datasets"]
    table = {**configgen.BENCHMARKS["swe"]["datasets"], **configgen.BENCHMARKS["tb"]["datasets"]}
    assert table == {key: value["nel_name"] for key, value in splits.items()}
    assert configgen.dataset_name("swe", "heldout") == "harbor://swebench-verified-heldout@1.0"
    assert configgen.dataset_name("tb", "harbor://terminal-bench/terminal-bench-2-1") == splits["tb21"]["nel_name"]
    with pytest.raises(configgen.ConfigError):
        configgen.dataset_name("swe", "tb21")
    with pytest.raises(configgen.ConfigError):
        configgen.dataset_name("tb", "harbor://terminal-bench/terminal-bench-2-1@1.0")


def test_library_imports_nothing_from_nel():
    code = ("import sys, importlib.util as u\n"
            f"s = u.spec_from_file_location('d153nel', {str(LIB / '__init__.py')!r}, "
            f"submodule_search_locations=[{str(LIB)!r}])\n"
            "m = u.module_from_spec(s); sys.modules['d153nel'] = m; s.loader.exec_module(m)\n"
            "import d153nel.register, d153nel.configgen, d153nel.entry\n"
            "bad = [n for n in sys.modules if n.split('.')[0] in ('nemo_evaluator', 'harbor', 'yaml')]\n"
            "print(bad); raise SystemExit(1 if bad else 0)\n")
    result = subprocess.run([sys.executable, "-I", "-B", "-c", code], capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr


def _fake_tree(tmp: Path) -> tuple[Path, Path, dict]:
    site = tmp / "site"
    files = {
        "nemo_evaluator": {"__init__.py": b"", "orchestration/__init__.py": b"", "a.py": b"x = 1\n"},
        "harbor": {"__init__.py": b"", "agents/terminus_2/terminus_2.py": b"y = 2\n"},
    }
    pins = {"format": 1}
    for package, entries in files.items():
        for rel, data in entries.items():
            path = site / package / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        pins["nel" if package == "nemo_evaluator" else "harbor"] = {
            "package": package, "files": {rel: sha256(data) for rel, data in entries.items()}}
    gym = tmp / "gym"
    (gym / "r").mkdir(parents=True)
    (gym / "r" / "recipe.yaml").write_bytes(b"a: 1\n")
    pins["gym"] = {"commit": "0" * 40, "files": {"r/recipe.yaml": sha256(b"a: 1\n")}}
    return site, gym, pins


def _run_verify(site: Path, gym: Path, pins: dict, tmp: Path, install: bool = False) -> subprocess.CompletedProcess:
    pins_path = tmp / "pins.json"
    pins_path.write_text(json.dumps(pins))
    action = (f"r.install({str(pins_path)!r})" if install
              else f"print(r.verify_pins({str(pins_path)!r}, {str(gym)!r})['nel']['files'])")
    code = ("import sys, importlib.util as u\n"
            f"s = u.spec_from_file_location('d153nel', {str(LIB / '__init__.py')!r}, "
            f"submodule_search_locations=[{str(LIB)!r}])\n"
            "m = u.module_from_spec(s); sys.modules['d153nel'] = m; s.loader.exec_module(m)\n"
            "import d153nel.register as r\n"
            "try:\n"
            f"    {action}\n"
            "except r.PinError as e:\n"
            "    print('PinError', e)\n"
            "    print('loaded', sorted(n for n in sys.modules if n.split('.')[0] in ('nemo_evaluator', 'harbor')))\n"
            "    raise SystemExit(7)\n")
    env = {"PATH": os.environ.get("PATH", ""), "PYTHONPATH": str(site)}
    return subprocess.run([sys.executable, "-B", "-c", code], capture_output=True, text=True, env=env)


def test_pin_check_passes_on_an_exact_tree(tmp_path):
    site, gym, pins = _fake_tree(tmp_path)
    result = _run_verify(site, gym, pins, tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == "3"


@pytest.mark.parametrize("drift", ["changed", "missing", "extra", "stray_pyc", "symlink", "gym", "format",
                                   "bytecode_ok"])
def test_pin_drift_refuses_before_any_import(tmp_path, drift):
    site, gym, pins = _fake_tree(tmp_path)
    if drift == "changed":
        (site / "nemo_evaluator" / "a.py").write_bytes(b"x = 2\n")
    elif drift == "missing":
        (site / "harbor" / "agents" / "terminus_2" / "terminus_2.py").unlink()
    elif drift == "extra":
        (site / "nemo_evaluator" / "planted.py").write_bytes(b"")
    elif drift == "stray_pyc":  # importable as a sourceless module, so not a cache
        (site / "nemo_evaluator" / "orchestration" / "planted.pyc").write_bytes(b"\0")
    elif drift == "symlink":
        (site / "nemo_evaluator" / "link.py").symlink_to(site / "nemo_evaluator" / "a.py")
    elif drift == "gym":
        (gym / "r" / "recipe.yaml").write_bytes(b"a: 2\n")
    elif drift == "format":
        pins["format"] = 2
    elif drift == "bytecode_ok":
        (site / "nemo_evaluator" / "__pycache__").mkdir()
        (site / "nemo_evaluator" / "__pycache__" / "a.cpython-312.pyc").write_bytes(b"\0")
    result = _run_verify(site, gym, pins, tmp_path)
    if drift == "bytecode_ok":
        assert result.returncode == 0, result.stdout + result.stderr
        return
    assert result.returncode == 7, result.stdout + result.stderr
    assert "loaded []" in result.stdout


def test_install_refuses_drift_and_imports_nothing(tmp_path):
    site, gym, pins = _fake_tree(tmp_path)
    (site / "nemo_evaluator" / "a.py").write_bytes(b"x = 3\n")
    result = _run_verify(site, gym, pins, tmp_path, install=True)
    assert result.returncode == 7, result.stdout + result.stderr
    assert "loaded []" in result.stdout


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell")
def test_reward_removal_command_on_a_scratch_tree(tmp_path):
    register = lib("register")
    root = tmp_path / "box"
    targets = [root / "logs" / "verifier" / "reward.txt", root / "logs" / "verifier" / "reward.json",
               root / "reward.txt"]
    assert register.REWARD_REMOVE_CMD == register.reward_remove_command(register.REWARD_FILES)
    assert register.REWARD_FILES == ("/logs/verifier/reward.txt", "/logs/verifier/reward.json", "/reward.txt")
    command = register.reward_remove_command(tuple(str(t) for t in targets))
    targets[0].parent.mkdir(parents=True)
    targets[0].write_text("1\n")
    targets[1].mkdir()  # a directory planted under the reward name
    (targets[1] / "x").write_text("1")
    targets[2].symlink_to(targets[0])
    result = subprocess.run(["sh", "-c", command], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert not any(os.path.lexists(t) for t in targets)
    # Nothing to remove is fine too.
    assert subprocess.run(["sh", "-c", command]).returncode == 0
    # A reward file that cannot be removed fails the command.
    targets[0].write_text("1\n")
    os.chmod(targets[0].parent, 0o555)
    try:
        if os.geteuid() == 0:
            pytest.skip("root can remove the file anyway")
        result = subprocess.run(["sh", "-c", command], capture_output=True, text=True)
        assert result.returncode == 3 and "still present" in result.stderr
    finally:
        os.chmod(targets[0].parent, 0o755)


def test_entry_argument_rules():
    entry = lib("entry")
    for bad in ([], ["eval"], ["eval", "status", "x"], ["run", "x"], ["eval", "run", "--bench", "x"],
                ["eval", "run", "cfg.yaml", "--background"], ["eval", "run", "cfg.yaml", "-O", "a=b"],
                ["eval", "run", "cfg.yaml", "--resume", "--resume"]):
        with pytest.raises(SystemExit):
            entry.parse_args(bad)


def test_entry_config_rules(tmp_path):
    pytest.importorskip("yaml")
    entry = lib("entry")
    good = {"_d153": {"generator": "d153nel.configgen", "pins_sha256": "a" * 64}, "cluster": {"type": "local"},
            "benchmarks": [{"sandbox": {"type": "docker"}}]}
    path = tmp_path / "c.yaml"
    path.write_text(json.dumps(good))
    assert entry.check_config(path, "a" * 64)["generator"] == "d153nel.configgen"
    with pytest.raises(SystemExit):
        entry.check_config(path, "b" * 64)
    for change in ({"_d153": None}, {"cluster": {"type": "slurm"}},
                   {"benchmarks": [{"sandbox": {"type": "ecs_fargate"}}]}, {"benchmarks": []}):
        bad = {**good, **change}
        path.write_text(json.dumps({k: v for k, v in bad.items() if v is not None}))
        with pytest.raises(SystemExit):
            entry.check_config(path)


@pytest.mark.skipif(NEL_OK or not os.environ.get("D153_NEL_PYTHON"),
                    reason="NEL is importable here, or D153_NEL_PYTHON is not set")
def test_nel_suite_in_nel_python():
    python = os.environ["D153_NEL_PYTHON"]
    probe = subprocess.run([python, "-c", "import pytest, nemo_evaluator, harbor"], capture_output=True, text=True)
    if probe.returncode != 0:
        pytest.skip(f"D153_NEL_PYTHON cannot import pytest, nemo_evaluator and harbor: {probe.stderr[-300:]}")
    result = subprocess.run([python, "-B", "-m", "pytest", "-q", "-p", "no:cacheprovider", str(Path(__file__))],
                            cwd=ROOT, capture_output=True, text=True)
    assert result.returncode == 0, result.stdout[-4000:] + result.stderr[-2000:]


# ---------------------------------------------------------- NEL fixtures


@pytest.fixture(scope="module")
def hooks():
    """register.install() once for this module; originals restored after."""
    register = lib("register")
    report = register.install(PINS)
    yield register, report
    register.uninstall()


@pytest.fixture
def ledger_env(tmp_path, monkeypatch):
    log = tmp_path / "ledger.jsonl"
    monkeypatch.setenv("D153_LEDGER_LOG", str(log))
    records = tmp_path / "records"
    records.mkdir()
    monkeypatch.setenv("D153_RECORDS_DIR", str(records))
    return log


def resolve(path: Path, monkeypatch):
    from nemo_evaluator.cli.eval import _load_config

    monkeypatch.chdir(LIB / "gym")
    return _load_config(str(path))


def generated(benchmark: str, dataset: str, tmp_path: Path, repeats: int = 1, shard: int = 0) -> Path:
    configgen = lib("configgen")
    out = tmp_path / f"out-{benchmark}-{dataset}-{shard}"
    return configgen.make_config(benchmark, dataset, repeats, shard, out, SERVED)


def get_path(data, path):
    for key in path:
        data = data[key]
    return data


def pop_path(data, path):
    for key in path[:-1]:
        data = data[key]
    return data.pop(path[-1])


# ------------------------------------------------- config and chains


@needs_nel
@pytest.mark.parametrize("benchmark,dataset,repeats", [("swe", "heldout", 1), ("swe", "full", 2), ("swe", "mini", 1),
                                                      ("tb", "tb21", 3)])
def test_config_resolves_to_recipe_plus_playbook(hooks, ledger_env, tmp_path, monkeypatch, benchmark, dataset,
                                                 repeats):
    configgen = lib("configgen")
    from nemo_evaluator.templates import resolve_template_path

    monkeypatch.setenv("POLICY_API_KEY", "recipe-placeholder")
    monkeypatch.delenv("HARBOR_ECS_REGION", raising=False)
    recipe = resolve(LIB / "gym" / configgen.BENCHMARKS[benchmark]["recipe"], monkeypatch)
    path = generated(benchmark, dataset, tmp_path, repeats=repeats, shard=2)
    gen = resolve(path, monkeypatch)
    a = recipe.model_dump(mode="json")
    b = gen.model_dump(mode="json")

    svc = ("services", "nemotron")
    assert get_path(b, svc + ("url",)) == "http://127.0.0.1:8000/v1/chat/completions"
    assert get_path(b, svc + ("model",)) == SERVED
    assert get_path(b, svc + ("api_key",)) == configgen.API_KEY_PLACEHOLDER
    assert get_path(b, svc + ("proxy", "interceptors")) == (
        get_path(a, svc + ("proxy", "interceptors")) + [{"name": "d153_ledger_tag", "config": {}}])
    assert get_path(b, ("benchmarks", 0, "name")) == configgen.dataset_name(benchmark, dataset)
    assert get_path(a, ("benchmarks", 0, "repeats")) == (5 if benchmark == "swe" else 8)
    assert get_path(b, ("benchmarks", 0, "repeats")) == repeats
    assert get_path(b, ("output", "dir")) == str((tmp_path / f"out-{benchmark}-{dataset}-2").resolve())
    sa, sb = get_path(a, ("benchmarks", 0, "sandbox")), get_path(b, ("benchmarks", 0, "sandbox"))
    assert sa["type"] == "ecs_fargate" and sb["type"] == "docker"
    assert (sb["cpus"], sb["memory"]) == (4.0, "8g")
    assert sa["cpu"] == "4096" and sa["memory"] == "8192"  # the shape the docker block restates
    assert sb["concurrency"] == sa["concurrency"] == 15
    for key in ("stateful", "capture_cmd", "verify_timeout", "scrub_git_history"):
        assert sb[key] == sa[key], key
    assert sb["stateful"] is (benchmark == "tb")
    for path_ in configgen.ALLOWED_DIFFERENCES:
        pop_path(a, path_)
        pop_path(b, path_)
    assert a == b

    bench = gen.benchmarks[0]
    if benchmark == "swe":
        system = gen.services["nemotron"].proxy.interceptors[0]
        assert system.name == "system_message" and system.config["strategy"] == "replace"
        assert sha256(system.config["system_message"].encode()) == SYSTEM_MESSAGE_SHA256
        template = resolve_template_path(bench.instruction_template)
        assert sha256(template.read_bytes()) == TEMPLATE_SHA256
        assert template.resolve() == (LIB / "gym" / RECIPES / "prompts" / "swebench-instruction.md").resolve()
        assert (bench.timeout, bench.solver.run_timeout, bench.solver.cmd_timeout) == (10800.0, 10800, 1800)
        assert bench.solver.agent == "openhands-sdk"
        assert bench.solver.agent_kwargs == {"max_iterations": 200, "version": "1.17.0",
                                             "llm_kwargs": {"timeout": 3600}}
    else:
        assert bench.instruction_template is None
        assert (bench.timeout, bench.solver.run_timeout, bench.solver.agent) == (3600.0, 7200, "terminus-2")
    assert bench.solver.timeout_strategy == "max"
    assert (bench.max_concurrent, bench.skip_failed, bench.max_system_retries) == (15, False, 3)
    import yaml

    raw = yaml.safe_load(path.read_text())
    assert raw["_d153"]["shard"] == 2 and raw["_d153"]["pins_sha256"] == sha256(PINS.read_bytes())


class Captured:
    """Builds the proxy through NeMo Evaluator's own ``_start_proxy`` and
    keeps the arguments it chose; only the listen address is changed to an
    ephemeral loopback port for the test (the chosen values are recorded)."""

    def __init__(self, cfg, upstream_url: str, with_tag: bool = True):
        import nemo_evaluator.adapters.proxy as proxy_module
        import nemo_evaluator.orchestration.orchestrator as orchestrator

        svc = cfg.services["nemotron"].model_copy(deep=True)
        if not with_tag:
            svc.proxy.interceptors = [i for i in svc.proxy.interceptors if i.name != "d153_ledger_tag"]
        self.kwargs: dict = {}
        original = proxy_module.start_adapter_proxy

        def capture(**kwargs):
            self.kwargs = dict(kwargs)
            return original(**{**kwargs, "port": 0, "listen_host": "127.0.0.1"})

        proxy_module.start_adapter_proxy = capture
        try:
            _, self.handle, self.store = orchestrator._start_proxy(
                upstream_url, cfg.get_model_id("nemotron"), cfg.get_api_key("nemotron"), svc, "nemotron", cfg)
        finally:
            proxy_module.start_adapter_proxy = original
        self.port = self.handle.port
        self.chain = self.handle._server.config.app.state.pipeline._chain

    def names(self):
        return [getattr(i, "_registry_name", None) for i in self.chain]

    def close(self):
        self.handle.stop()
        if self.store is not None:
            self.store.close()


class Stub:
    """Threaded HTTP/1.1 upstream that records every request and answers
    with the bytes a responder returns (status, header pairs, body)."""

    def __init__(self, responder):
        stub = self
        self.responder = responder
        self.requests: list[dict] = []
        self.lock = threading.Lock()

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self):  # noqa: N802
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                record = {"method": "POST", "path": self.path, "headers": list(self.headers.items()), "body": body}
                with stub.lock:
                    stub.requests.append(record)
                    status, headers, payload = stub.responder(record, len(stub.requests) - 1)
                self.send_response_only(status)
                for name, value in headers:
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/v1/chat/completions"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def send(port: int, method: str, path: str, headers: list, body: bytes):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=120)
    conn.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
    names = {name.lower() for name, _ in headers}
    for name, value in headers:
        if name.lower() == "host":
            value = f"127.0.0.1:{port}"
        elif name.lower() == "content-length":
            value = str(len(body))
        conn.putheader(name, value)
    if "content-length" not in names:
        conn.putheader("Content-Length", str(len(body)))
    conn.endheaders(body)
    response = conn.getresponse()
    data = response.read()
    result = (response.status, response.getheaders(), data)
    conn.close()
    return result


def load_fixture(name: str) -> list[dict]:
    raw = lzma.decompress((FIXTURES / f"{name}.jsonl.xz").read_bytes()).decode()
    return [json.loads(line) for line in raw.splitlines() if line.strip()]


def b64(data: str) -> bytes:
    return base64.b64decode(data)


def recorded_response(record: dict):
    response = record["response"]
    return response["status"], [tuple(pair) for pair in response["headers"]], b64(response["body_b64"])


def proxy_date_masked(headers):
    """The proxy's own ``date`` header (the first, from uvicorn) carries the
    current time; every other header must match."""
    out, seen = [], False
    for name, value in headers:
        if name.lower() == "date" and not seen:
            seen = True
            value = "<proxy date>"
        out.append((name.lower(), value))
    return out


def upstream_masked(headers, drop=()):
    out = []
    for name, value in headers:
        low = name.lower()
        if low in drop:
            continue
        if low in ("host", "authorization"):
            value = f"<{low}>"
        out.append((name, value))
    return out


def run_chain(cfg, upstream_records, client_records, with_tag, extra=(), responder=None):
    """Replay client records through a fresh proxy; returns per call results."""
    def replay(record, index):
        if index < len(upstream_records):
            return recorded_response(upstream_records[index])
        return recorded_response(upstream_records[0])

    stub = Stub(responder or replay)
    proxy = Captured(cfg, stub.url, with_tag=with_tag)
    try:
        client = []
        for record in list(client_records) + list(extra):
            status, headers, body = send(proxy.port, record["method"], record["path"],
                                         [tuple(p) for p in record["headers"]], b64(record["body_b64"]))
            client.append({"status": status, "headers": headers, "body": body,
                           "upstream_count": len(stub.requests)})
        return {"client": client, "upstream": list(stub.requests), "names": proxy.names(), "kwargs": proxy.kwargs}
    finally:
        proxy.close()
        stub.close()


def turn_map(client_records):
    turns, counts = [], {}
    for record in client_records:
        sid = re.match(r"^/s/([0-9a-f]+)/", record["path"]).group(1)
        counts[sid] = counts.get(sid, 0) + 1
        turns.append(counts[sid])
    return turns


def assert_runs_equal(plain, tagged):
    assert len(plain["client"]) == len(tagged["client"])
    for a, b in zip(plain["client"], tagged["client"], strict=True):
        assert a["status"] == b["status"]
        assert a["body"] == b["body"]
        assert proxy_date_masked(a["headers"]) == proxy_date_masked(b["headers"])
    assert len(plain["upstream"]) == len(tagged["upstream"])
    allowed = ("x-request-id", "x-data-parallel-rank")

    def kept(headers):  # Host names each run's own stub port, a test artifact
        return [(n, "<stub>" if n.lower() == "host" else v) for n, v in headers if n.lower() not in allowed]

    for a, b in zip(plain["upstream"], tagged["upstream"], strict=True):
        assert a["body"] == b["body"]
        assert (a["method"], a["path"]) == (b["method"], b["path"])
        assert kept(a["headers"]) == kept(b["headers"])
        assert not any(n.lower() == "x-data-parallel-rank" for n, _ in b["headers"])


def assert_ledger(tagged, log: Path):
    lines = [json.loads(line) for line in log.read_text().splitlines()]
    assert len(lines) == len(tagged["upstream"])
    seq: dict[str, int] = {}
    for line, request in zip(lines, tagged["upstream"], strict=True):
        ids = [v for n, v in request["headers"] if n.lower() == "x-request-id"]
        assert ids == [line["key"]]
        match = KEY_RE.match(line["key"])
        assert match and match.group(1) == line["sid"]
        seq[line["sid"]] = seq.get(line["sid"], 0) + 1
        assert int(match.group(2)) == seq[line["sid"]]
        assert isinstance(line["t"], float)
    assert len({line["key"] for line in lines}) == len(lines)


def text_of(content) -> str:
    if isinstance(content, list):
        return "".join(p.get("text", "") for p in content if isinstance(p, dict))
    return content if isinstance(content, str) else ""


def system_text(body: dict) -> str:
    return text_of(body["messages"][0]["content"])


def starts_think(message: dict) -> bool:
    return text_of(message.get("content")).startswith("<think>")


@needs_nel
@pytest.mark.parametrize("benchmark", ["swe", "tb"])
def test_chain_order_and_configs(hooks, ledger_env, tmp_path, monkeypatch, benchmark):
    from nemo_evaluator.adapters.types import ResponseInterceptor

    configgen = lib("configgen")
    cfg = resolve(generated(benchmark, "heldout" if benchmark == "swe" else "tb21", tmp_path), monkeypatch)
    proxy = Captured(cfg, "http://127.0.0.1:8000/v1/chat/completions")
    try:
        assert proxy.names() == (SWE_REQUEST_CHAIN if benchmark == "swe" else TB_REQUEST_CHAIN)
        response = [i._registry_name for i in reversed(proxy.chain) if isinstance(i, ResponseInterceptor)]
        assert response == RESPONSE_ORDER
        by_name = {i._registry_name: i for i in proxy.chain}
        if benchmark == "swe":
            assert sha256(by_name["system_message"]._message.encode()) == SYSTEM_MESSAGE_SHA256
            assert by_name["system_message"]._strategy == "replace"
            counter = by_name["turn_counter"]
            assert (counter._max, counter._position.value, counter._trigger.value) == (200, "system_message",
                                                                                      "threshold")
        assert by_name["drop_params"]._params == DROPPED_PARAMS
        assert (by_name["reasoning_replay"]._mode, by_name["reasoning_replay"]._max) == ("think_tags", 10000)
        assert by_name["payload_modifier"]._add == {"temperature": 1.0, "top_p": 0.95}
        assert not (by_name["payload_modifier"]._remove or by_name["payload_modifier"]._rename)
        endpoint = by_name["endpoint"]
        assert endpoint._extra_body == EXTRA_BODY
        assert (endpoint._timeout.total, endpoint._max_retries) == (3600, 0)
        assert endpoint._upstream_url == "http://127.0.0.1:8000/v1"
        assert endpoint._api_key == configgen.API_KEY_PLACEHOLDER
        kwargs = proxy.kwargs
        assert (kwargs["request_timeout"], kwargs["max_retries"], kwargs["extra_body"]) == (3600, 0, EXTRA_BODY)
        assert kwargs["model_id"] == SERVED and kwargs["upstream_url"].endswith("/v1/chat/completions")
        assert kwargs["max_concurrent_upstream"] == 64 and kwargs["extra_headers"] is None
        # NeMo Evaluator listens on all interfaces when a benchmark uses a
        # docker type sandbox (orchestrator._adapter_proxy_listen_host); the
        # Judge runs with loopback only, so this is still loopback there.
        assert kwargs["listen_host"] == "0.0.0.0" and "port" not in kwargs
        manifest = json.loads((FIXTURES / "manifest.json").read_text())
        recorded = manifest["proxy_interceptors"]["openhands" if benchmark == "swe" else "terminus"]
        assert [s["name"] for s in kwargs["interceptor_specs"]] == recorded[:-2] + ["d153_ledger_tag"] + recorded[-2:]
    finally:
        proxy.close()


@needs_nel
def test_chain_replay_openhands(hooks, tmp_path, monkeypatch):
    cfg = resolve(generated("swe", "heldout", tmp_path), monkeypatch)
    client = load_fixture("openhands/client")
    upstream = load_fixture("openhands/upstream")
    derived = [r for r in load_fixture("derived/system_variants") if r["source"] == "openhands/client"]
    for index, record in enumerate(derived):  # fresh sessions: the recorded one is past its budget
        record["path"] = re.sub(r"^/s/[0-9a-f]+/", f"/s/dd{index:014x}/", record["path"])
    runs = {}
    for with_tag in (False, True):
        log = tmp_path / f"ledger-{with_tag}.jsonl"
        monkeypatch.setenv("D153_LEDGER_LOG", str(log))
        runs[with_tag] = run_chain(cfg, upstream, client, with_tag, extra=derived)
    plain, tagged = runs[False], runs[True]
    assert_runs_equal(plain, tagged)
    assert_ledger(tagged, tmp_path / "ledger-True.jsonl")
    assert not (tmp_path / "ledger-False.jsonl").exists()

    # The replay reproduces the recording byte for byte (both runs).
    n = len(client)
    for run in (plain, tagged):
        assert len(run["upstream"]) == len(upstream) + len(derived)
        for got, want in zip(run["client"][:n], client, strict=True):
            status, headers, body = recorded_response(want)
            assert (got["status"], got["body"]) == (status, body), want["seq"]
            assert proxy_date_masked(got["headers"]) == proxy_date_masked(headers), want["seq"]
        for got, want in zip(run["upstream"][:len(upstream)], upstream, strict=True):
            assert got["body"] == b64(want["body_b64"]), want["seq"]
            assert got["path"] == want["path"]
            assert upstream_masked(got["headers"], drop=("x-request-id",)) == \
                upstream_masked([tuple(p) for p in want["headers"]]), want["seq"]

    # C1 plan cases on the recorded session.
    turns = turn_map(client)
    index_of, k = {}, 0
    for i, record in enumerate(client):
        if record["response"]["status"] != 429:
            index_of[turns[i]] = k
            k += 1
    bodies = {t: json.loads(plain["upstream"][index_of[t]]["body"]) for t in (159, 160, 189, 190, 200)}
    assert "[SYSTEM]" not in system_text(bodies[159])
    assert f"[SYSTEM] Turn 160/200 {EM_DASH} 40 turns remaining." in system_text(bodies[160])
    assert f"[SYSTEM] Turn 189/200 {EM_DASH} 11 turns remaining." in system_text(bodies[189])
    assert f"[SYSTEM] URGENT: Turn 190/200 {EM_DASH} only 10 turn(s) left." in system_text(bodies[190])
    assert f"[SYSTEM] URGENT: Turn 200/200 {EM_DASH} only 0 turn(s) left." in system_text(bodies[200])
    for body in bodies.values():
        assert [m["role"] for m in body["messages"]].count("system") == 1
        assert system_text(body).startswith(system_text(json.loads(plain["upstream"][0]["body"]))[:200])
        assert body["temperature"] == 1.0 and body["top_p"] == 0.95
        assert body["chat_template_kwargs"] == {"enable_thinking": True} and body["skip_special_tokens"] is False
        assert not DROPPED_PARAMS & set(body)
    first_201 = turns.index(201)
    assert plain["client"][first_201]["status"] == 429
    assert json.loads(plain["client"][first_201]["body"])["error"]["code"] == "session_budget_exhausted"
    assert plain["client"][first_201]["upstream_count"] == index_of[200] + 1
    # Tool id replays: reasoning comes back as think tags on replayed turns.
    manifest = json.loads((FIXTURES / "manifest.json").read_text())
    candidates = manifest["cases"]["replay_candidates"]["openhands"]["tool_id"]
    seqs = [r["seq"] for r in client]
    for seq in candidates[:5] + candidates[-5:]:
        i = seqs.index(seq)
        if client[i]["response"]["status"] == 429:
            continue
        sent = json.loads(b64(client[i]["body_b64"]))
        got = json.loads(plain["upstream"][index_of[turns[i]]]["body"])
        replayed = [m for m in got["messages"] if m.get("role") == "assistant" and m.get("tool_calls")]
        original = [m for m in sent["messages"] if m.get("role") == "assistant" and m.get("tool_calls")]
        assert replayed and all(starts_think(m) for m in replayed), seq
        assert not any(starts_think(m) for m in original), seq
    # Derived system shapes: one system message at the front, the recipe's.
    for got in plain["upstream"][len(upstream):]:
        body = json.loads(got["body"])
        assert [m["role"] for m in body["messages"]].count("system") == 1
        assert body["messages"][0]["role"] == "system"


@needs_nel
def test_chain_replay_terminus(hooks, tmp_path, monkeypatch):
    cfg = resolve(generated("tb", "tb21", tmp_path), monkeypatch)
    client = load_fixture("terminus/client")
    upstream = load_fixture("terminus/upstream")
    derived = [r for r in load_fixture("derived/system_variants") if r["source"] == "terminus/client"]
    for index, record in enumerate(derived):
        record["path"] = re.sub(r"^/s/[0-9a-f]+/", f"/s/de{index:014x}/", record["path"])
    runs = {}
    for with_tag in (False, True):
        monkeypatch.setenv("D153_LEDGER_LOG", str(tmp_path / f"ledger-{with_tag}.jsonl"))
        runs[with_tag] = run_chain(cfg, upstream, client, with_tag, extra=derived)
    plain, tagged = runs[False], runs[True]
    assert_runs_equal(plain, tagged)
    assert_ledger(tagged, tmp_path / "ledger-True.jsonl")
    n = len(client)
    for run in (plain, tagged):
        assert len(run["upstream"]) == len(upstream) + len(derived)
        for got, want in zip(run["client"][:n], client, strict=True):
            status, headers, body = recorded_response(want)
            assert (got["status"], got["body"]) == (status, body), want["seq"]
            assert proxy_date_masked(got["headers"]) == proxy_date_masked(headers), want["seq"]
        for got, want in zip(run["upstream"][:len(upstream)], upstream, strict=True):
            assert got["body"] == b64(want["body_b64"]), want["seq"]
            assert upstream_masked(got["headers"], drop=("x-request-id",)) == \
                upstream_masked([tuple(p) for p in want["headers"]]), want["seq"]
    statuses = [c["status"] for c in plain["client"][:n]]
    assert statuses.count(400) == 2
    manifest = json.loads((FIXTURES / "manifest.json").read_text())
    seqs = [r["seq"] for r in client]
    for seq in manifest["cases"]["replay_candidates"]["terminus"]["content_hash"][:6]:
        i = seqs.index(seq)
        got = json.loads(plain["upstream"][i]["body"])
        assert any(m.get("role") == "assistant" and starts_think(m) for m in got["messages"]), seq
        assert got["temperature"] == 1.0 and got["top_p"] == 0.95
    for got in plain["upstream"][len(upstream):]:
        body = json.loads(got["body"])
        assert body["messages"][0]["role"] == "system"
        assert [m["role"] for m in body["messages"]].count("system") == 1


def _small_request(sid: str, text: str, extra_headers=(), messages=None) -> dict:
    body = {"model": SERVED, "messages": messages or [{"role": "user", "content": text}], "max_tokens": 77}
    raw = json.dumps(body).encode()
    headers = [("Host", "x"), ("Content-Type", "application/json"), ("User-Agent", "d153-test"),
               *extra_headers, ("Content-Length", str(len(raw)))]
    return {"method": "POST", "path": f"/s/{sid}/chat/completions" if sid else "/chat/completions",
            "headers": headers, "body_b64": base64.b64encode(raw).decode()}


def _answer(tool_ids=(), reasoning="r", content=""):
    message = {"role": "assistant", "content": content or None, "reasoning": reasoning}
    if tool_ids:
        message["tool_calls"] = [{"id": tid, "type": "function", "function": {"name": "terminal", "arguments": "{}"}}
                                 for tid in tool_ids]
    body = {"id": "chatcmpl-x", "object": "chat.completion", "created": 1, "model": SERVED,
            "choices": [{"index": 0, "message": message, "finish_reason": "tool_calls" if tool_ids else "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}}
    data = json.dumps(body, separators=(",", ":")).encode()
    return 200, [("content-type", "application/json"), ("content-length", str(len(data)))], data


@needs_nel
def test_chain_synthetic_cases(hooks, tmp_path, monkeypatch):
    """Synthetic C1 plan cases no scaffold recording contains: client
    x-request-id and x-data-parallel-rank headers, reasoning replay LRU
    eviction at 10000 entries, and the turn counter's 900 s idle collector
    under a fake clock. Run without and with the tag; only the two headers
    may differ."""
    import nemo_evaluator.adapters.interceptors.turn_counter as turn_counter

    cfg = resolve(generated("swe", "heldout", tmp_path), monkeypatch)
    clock = {"offset": 0.0}
    real = time.monotonic
    monkeypatch.setattr(turn_counter, "time", types.SimpleNamespace(monotonic=lambda: real() + clock["offset"]))

    per_call = 2500

    def responder(record, index):
        body = json.loads(record["body"])
        text = body["messages"][-1].get("content")
        text = text if isinstance(text, str) else ""
        match = re.match(r"fill (\d)", text)
        if match:
            r = int(match.group(1))
            return _answer([f"call-{r}-{i}" for i in range(per_call)], reasoning=f"reason-{r}")
        return _answer(content="ok", reasoning=f"plain-{index}")

    sid_h, sid_e, sid_k, sid_g = "aa" * 8, "ee" * 8, "cc" * 8, "bb" * 8
    script = [_small_request(sid_h, "headers", extra_headers=(("X-Request-Id", "client-chosen"),
                                                             ("X-Data-Parallel-Rank", "1")))]
    script += [_small_request(sid_e, f"fill {r}") for r in range(5)]

    def tool_turn(tid):
        return [{"role": "assistant", "content": "", "tool_calls": [
                    {"id": tid, "type": "function", "function": {"name": "terminal", "arguments": "{}"}}]},
                {"role": "tool", "tool_call_id": tid, "content": "out"}]

    probe = [{"role": "user", "content": "probe"}] + tool_turn("call-0-0") + tool_turn("call-1-0") + \
        tool_turn(f"call-4-{per_call - 1}") + [{"role": "user", "content": "next"}]
    script.append(_small_request(sid_e, "", messages=probe))
    script += [_small_request(sid_k, f"k {i}") for i in range(160)]
    script += [_small_request(sid_g, f"g {i}") for i in range(159)]
    no_session = _small_request(None, "no session")

    runs = {}
    for with_tag in (False, True):
        clock["offset"] = 0.0
        monkeypatch.setenv("D153_LEDGER_LOG", str(tmp_path / f"ledger-{with_tag}.jsonl"))
        stub = Stub(responder)
        proxy = Captured(cfg, stub.url, with_tag=with_tag)
        try:
            results = []
            for record in script:
                results.append(send(proxy.port, "POST", record["path"], record["headers"], b64(record["body_b64"])))
            clock["offset"] = 1000.0  # past the 900 s idle limit and the 300 s collector interval
            results.append(send(proxy.port, "POST", f"/s/{sid_g}/chat/completions",
                                _small_request(sid_g, "g after idle")["headers"],
                                b64(_small_request(sid_g, "g after idle")["body_b64"])))
            before = len(stub.requests)
            results.append(send(proxy.port, "POST", no_session["path"], no_session["headers"],
                                b64(no_session["body_b64"])))
            runs[with_tag] = {"client": [{"status": s, "headers": h, "body": b} for s, h, b in results],
                              "upstream": list(stub.requests), "no_session_reached": len(stub.requests) > before}
        finally:
            proxy.close()
            stub.close()
    plain, tagged = runs[False], runs[True]
    # The no session call differs by design (the tag refuses it): compare the rest.
    last_plain, last_tagged = plain["client"].pop(), tagged["client"].pop()
    assert last_plain["status"] == 200 and plain["no_session_reached"]
    assert last_tagged["status"] == 500 and not tagged["no_session_reached"]
    assert json.loads(last_tagged["body"])["error"]["type"] == "server_error"
    plain["upstream"] = plain["upstream"][:-1]
    assert_runs_equal(plain, tagged)
    assert_ledger(tagged, tmp_path / "ledger-True.jsonl")

    first_plain = dict((n.lower(), v) for n, v in plain["upstream"][0]["headers"])
    first_tagged = dict((n.lower(), v) for n, v in tagged["upstream"][0]["headers"])
    assert first_plain["x-request-id"] == "client-chosen" and first_plain["x-data-parallel-rank"] == "1"
    assert KEY_RE.match(first_tagged["x-request-id"]) and "x-data-parallel-rank" not in first_tagged
    assert first_tagged["x-request-id"].startswith(sid_h + ".000001.")

    probe_body = json.loads(plain["upstream"][6]["body"])
    assistants = [m for m in probe_body["messages"] if m["role"] == "assistant"]
    assert not starts_think(assistants[0])  # evicted (the oldest 2501 of 12501 entries)
    assert assistants[1]["content"].startswith("<think>reason-1</think>")
    assert assistants[2]["content"].startswith("<think>reason-4</think>")

    k_body = json.loads(plain["upstream"][7 + 159]["body"])
    assert f"[SYSTEM] Turn 160/200 {EM_DASH} 40 turns remaining." in system_text(k_body)
    g_after = json.loads(plain["upstream"][-1]["body"])
    assert "[SYSTEM]" not in system_text(g_after)  # the collector dropped the idle session: turn 1 again


# ---------------------------------------------------------------- hooks


class FakeBackend(types.ModuleType):
    def __init__(self):
        super().__init__("d153nel.backend")
        created = self.created = []

        class BackendConfig:
            def __init__(self, **kwargs):
                self.__dict__.update(kwargs)

        class RsiSandboxManager:
            def __init__(self, concurrency, cfg):
                self.concurrency, self.cfg = concurrency, cfg
                created.append(self)

        self.BackendConfig = BackendConfig
        self.RsiSandboxManager = RsiSandboxManager


def backend_json(tmp_path: Path, **overrides) -> Path:
    data = {"benchmark": "swe", "relay": True, "agent_network": "none", "verify_network_default": "none",
            "public_verify_ids": [], "lifetime_sec": 14400, "cpus": 4, "memory_mb": 8192,
            "pins_path": "/x", "layers_dir": "/x", "mirror_dir": "/x", "records_dir": str(tmp_path),
            "thread_pool": 128, **overrides}
    path = tmp_path / f"backend-{len(list(tmp_path.glob('backend-*')))}.json"
    path.write_text(json.dumps(data))
    return path


@needs_nel
def test_h1_installed_and_refusals(hooks, tmp_path, monkeypatch):
    import nemo_evaluator.orchestration.orchestrator as orchestrator
    from nemo_evaluator.config.sandboxes import ApptainerSandbox, DockerSandbox, EcsFargateSandbox, NoSandbox

    register, _ = hooks
    factory = orchestrator._make_sandbox_manager
    assert getattr(factory, register.MARK) == "H1" and factory.__wrapped__.__name__ == "_make_sandbox_manager"
    fake = FakeBackend()
    monkeypatch.setitem(sys.modules, "d153nel.backend", fake)
    good = DockerSandbox(concurrency=15, cpus=4.0, memory="8g", stateful=False)
    monkeypatch.delenv("D153_SANDBOX_CONFIG", raising=False)
    with pytest.raises(register.HookError, match="D153_SANDBOX_CONFIG"):
        factory(good)
    monkeypatch.setenv("D153_SANDBOX_CONFIG", str(backend_json(tmp_path)))
    manager = factory(good)
    assert manager.concurrency == 15 and manager.cfg.cpus == 4 and manager.cfg.memory_mb == 8192
    for other in (EcsFargateSandbox(), NoSandbox(), ApptainerSandbox()):
        with pytest.raises(register.HookError, match="refusing sandbox config"):
            factory(other)
    bad_blocks = [DockerSandbox(concurrency=15), DockerSandbox(concurrency=15, cpus=4.0, memory="4g"),
                  DockerSandbox(concurrency=15, cpus=4.0, memory="8g", stateful=True),
                  DockerSandbox(concurrency=15, cpus=4.0, memory="8g", image="x"),
                  DockerSandbox(concurrency=15, cpus=4.0, memory="8g", container_env={"A": "1"})]
    for block in bad_blocks:
        with pytest.raises(register.HookError, match="refusing the docker sandbox block"):
            factory(block)
    monkeypatch.setenv("D153_SANDBOX_CONFIG", str(backend_json(tmp_path, benchmark="tb")))
    assert factory(DockerSandbox(concurrency=15, cpus=4.0, memory="8g", stateful=True)).cfg.benchmark == "tb"
    with pytest.raises(register.HookError):
        factory(good)  # stateless block with a TB backend config
    monkeypatch.setenv("D153_SANDBOX_CONFIG", str(backend_json(tmp_path, cpus=2)))
    with pytest.raises(register.HookError, match="cpus"):
        factory(good)


@needs_nel
@pytest.mark.parametrize("benchmark,dataset", [("swe", "heldout"), ("tb", "tb21")])
def test_h1_accepts_the_generated_block(hooks, tmp_path, monkeypatch, benchmark, dataset):
    import nemo_evaluator.orchestration.orchestrator as orchestrator

    cfg = resolve(generated(benchmark, dataset, tmp_path), monkeypatch)
    fake = FakeBackend()
    monkeypatch.setitem(sys.modules, "d153nel.backend", fake)
    monkeypatch.setenv("D153_SANDBOX_CONFIG", str(backend_json(tmp_path, benchmark=benchmark)))
    manager = orchestrator._make_sandbox_manager(cfg.benchmarks[0].sandbox)
    assert manager is fake.created[-1] and manager.concurrency == 15


@needs_nel
def test_h1_uses_the_backend_loader_when_present(hooks, tmp_path, monkeypatch):
    import nemo_evaluator.orchestration.orchestrator as orchestrator
    from nemo_evaluator.config.sandboxes import DockerSandbox

    fake = FakeBackend()
    loaded = []

    def from_json(path):
        loaded.append(path)
        return fake.BackendConfig(**json.loads(Path(path).read_text()))

    fake.BackendConfig.from_json = staticmethod(from_json)
    monkeypatch.setitem(sys.modules, "d153nel.backend", fake)
    path = backend_json(tmp_path)
    monkeypatch.setenv("D153_SANDBOX_CONFIG", str(path))
    manager = orchestrator._make_sandbox_manager(DockerSandbox(concurrency=15, cpus=4.0, memory="8g"))
    assert loaded == [str(path)] and manager.cfg.benchmark == "swe"


@needs_nel
@pytest.mark.parametrize("benchmark,dataset", [("swe", "heldout"), ("tb", "tb21")])
def test_h1_contract_with_the_sandbox_backend(hooks, tmp_path, monkeypatch, benchmark, dataset):
    """The generated docker block against the sandbox backend's own config
    loader (work package 2), when that module is in the tree."""
    register, _ = hooks
    if not (LIB / "backend.py").is_file():
        pytest.skip("the sandbox backend (work package 2) is not in the tree")
    try:
        backend = lib("backend")
    except Exception as error:  # noqa: BLE001
        pytest.skip(f"the sandbox backend does not import here: {type(error).__name__}: {error}")
    cfg = resolve(generated(benchmark, dataset, tmp_path), monkeypatch)
    path = tmp_path / "backend.json"
    path.write_text(json.dumps({"benchmark": benchmark, "relay": benchmark == "swe",
                                "agent_network": "none" if benchmark == "swe" else "public",
                                "verify_network_default": "none" if benchmark == "swe" else "public",
                                "pins_path": str(tmp_path / "images.json"), "records_dir": str(tmp_path)}))
    loaded = register.load_backend_config(backend, str(path))
    register.check_docker_block(cfg.benchmarks[0].sandbox, {"benchmark": loaded.benchmark, "cpus": loaded.cpus,
                                                            "memory_mb": loaded.memory_mb})


class FakeSandbox:
    def __init__(self, url=None, rc=0):
        self.url, self.rc, self.commands = url, rc, []

    def resolved_endpoint_url(self, env_var):
        assert env_var == "MODEL_BASE_URL"
        return self.url

    async def exec(self, command, timeout_sec=180, **kwargs):
        from nemo_evaluator.sandbox.base import ExecResult

        self.commands.append((command, timeout_sec))
        return ExecResult(stdout="", stderr="planted" if self.rc else "", return_code=self.rc)


def _seed(task_id="django__django-12050"):
    return types.SimpleNamespace(metadata={"task_id": task_id})


@needs_nel
def test_h3_session_stamp_and_attempt_records(hooks, ledger_env, tmp_path, monkeypatch):
    from nemo_evaluator.engine.eval_loop import _solver_accepts_sandbox
    from nemo_evaluator.engine.model_call_context import AttemptContext, attempt_context
    from nemo_evaluator.errors import InfraError
    from nemo_evaluator.solvers.base import ErrorKind, SolveResult
    from nemo_evaluator.solvers.harbor import HarborSolver

    register, _ = hooks
    installed = HarborSolver.solve
    assert getattr(installed, register.MARK) == "H3" and installed.__wrapped__.__qualname__ == "HarborSolver.solve"
    assert _solver_accepts_sandbox(types.SimpleNamespace(solve=installed))
    calls = []

    async def original(self, task, sandbox=None):
        calls.append(task)
        if task.metadata["task_id"] == "boom":
            raise InfraError("sandbox died")
        return SolveResult(response="", scoring_details={"method": "x"}, error_kind=ErrorKind.SOLVE_TIMEOUT)

    wrapped = register._wrap_solve(original)
    sid = "0123456789abcdef"

    async def run(task, sandbox, ctx_sid):
        with attempt_context(AttemptContext(adapter_session_id=ctx_sid) if ctx_sid else None):
            return await wrapped(None, task, sandbox=sandbox)

    result = asyncio.run(run(_seed(), FakeSandbox(f"http://127.0.0.1:4000/s/{sid}"), sid))
    assert result.scoring_details == {"method": "x", "d153": {"session": sid}}
    result = asyncio.run(run(_seed(), FakeSandbox(None), sid))  # context only
    assert result.scoring_details["d153"] == {"session": sid}
    result = asyncio.run(run(_seed(), FakeSandbox(f"http://127.0.0.1:4100/s/{sid}"), None))  # sandbox only
    assert result.scoring_details["d153"] == {"session": sid}
    with pytest.raises(InfraError):
        asyncio.run(run(_seed("boom"), FakeSandbox(f"http://h/s/{sid}"), sid))
    lines = [json.loads(line) for line in (tmp_path / "records" / "attempts.jsonl").read_text().splitlines()]
    assert [line["outcome"] for line in lines] == ["solve_timeout"] * 3 + ["raised:InfraError"]
    assert all(line["session"] == sid and line["t0"] <= line["t1"] for line in lines)
    assert [line["task"] for line in lines] == ["django__django-12050"] * 3 + ["boom"]
    before = len(calls)
    with pytest.raises(register.HookError, match="disagree"):
        asyncio.run(run(_seed(), FakeSandbox("http://h/s/ffffffffffffffff"), sid))
    with pytest.raises(register.HookError, match="no adapter session"):
        asyncio.run(run(_seed(), FakeSandbox(None), None))
    monkeypatch.delenv("D153_RECORDS_DIR")
    with pytest.raises(register.HookError, match="D153_RECORDS_DIR"):
        asyncio.run(run(_seed(), FakeSandbox(f"http://h/s/{sid}"), sid))
    assert len(calls) == before  # refused before the solver ran


@needs_nel
def test_h4_removes_stale_rewards_before_verify(hooks):
    from nemo_evaluator.environments.base import VerifyResult
    from nemo_evaluator.environments.harbor import HarborEnvironment
    from nemo_evaluator.errors import InfraError

    register, _ = hooks
    assert getattr(HarborEnvironment.verify, register.MARK) == "H4"
    assert HarborEnvironment.verify.__wrapped__.__qualname__ == "HarborEnvironment.verify"
    order = []

    async def original(self, response, expected, sandbox=None, **metadata):
        order.append(("verify", response, expected, metadata))
        return VerifyResult(reward=1.0)

    wrapped = register._wrap_verify(original)
    sandbox = FakeSandbox()
    sandbox_exec = sandbox.exec

    async def tracking_exec(command, timeout_sec=180, **kwargs):
        order.append(("exec", command))
        return await sandbox_exec(command, timeout_sec, **kwargs)

    sandbox.exec = tracking_exec
    result = asyncio.run(wrapped(None, "resp", "", sandbox=sandbox, task_dir="/t"))
    assert result.reward == 1.0
    assert order == [("exec", register.REWARD_REMOVE_CMD), ("verify", "resp", "", {"task_dir": "/t"})]
    for path in ("/logs/verifier/reward.txt", "/logs/verifier/reward.json", "/reward.txt"):
        assert path in register.REWARD_REMOVE_CMD
    failing = FakeSandbox(rc=3)
    order.clear()
    with pytest.raises(InfraError, match="stale reward"):
        asyncio.run(wrapped(None, "resp", "", sandbox=failing))
    assert order == []
    assert asyncio.run(wrapped(None, "resp", "", sandbox=None)).reward == 1.0  # NEL's own no sandbox path


@needs_nel
def test_h2_registration_and_install_idempotent(hooks):
    from nemo_evaluator.adapters.registry import InterceptorRegistry

    register, report = hooks
    assert InterceptorRegistry.resolve_class("d153_ledger_tag") is lib("ledger_tag").Interceptor
    assert report["hooks"] == ["H1", "H2", "H3", "H4"]
    assert report["nel"]["files"] == 205 and report["harbor"]["files"] == 235 and report["gym"]["files"] == 5
    assert register.install(PINS) is report


@needs_nel
def test_install_and_uninstall_in_a_fresh_process():
    code = ("import importlib.util as u, sys\n"
            f"s = u.spec_from_file_location('d153nel', {str(LIB / '__init__.py')!r}, "
            f"submodule_search_locations=[{str(LIB)!r}])\n"
            "m = u.module_from_spec(s); sys.modules['d153nel'] = m; s.loader.exec_module(m)\n"
            "import d153nel.register as r\n"
            "import nemo_evaluator.orchestration.orchestrator as o\n"
            "from nemo_evaluator.solvers.harbor import HarborSolver as S\n"
            "from nemo_evaluator.environments.harbor import HarborEnvironment as E\n"
            "from nemo_evaluator.adapters.registry import InterceptorRegistry as I\n"
            "before = (o._make_sandbox_manager, S.solve, E.verify)\n"
            f"rep = r.install({str(PINS)!r})\n"
            "assert [getattr(f, r.MARK) for f in (o._make_sandbox_manager, S.solve, E.verify)] == ['H1', 'H3', 'H4']\n"
            "assert 'd153_ledger_tag' in I.available()\n"
            f"assert r.install({str(PINS)!r}) is rep\n"
            "r.uninstall()\n"
            "assert (o._make_sandbox_manager, S.solve, E.verify) == before\n"
            "assert 'd153_ledger_tag' not in I.available()\n"
            "print('ok')\n")
    result = subprocess.run([sys.executable, "-B", "-c", code], capture_output=True, text=True)
    assert result.returncode == 0 and result.stdout.strip() == "ok", result.stdout + result.stderr[-3000:]


# ------------------------------------------------------------ ledger tag


@needs_nel
def test_ledger_tag_headers_only(tmp_path, monkeypatch):
    from nemo_evaluator.adapters.types import AdapterRequest, InterceptorContext

    tag_module = lib("ledger_tag")
    monkeypatch.delenv("D153_LEDGER_LOG", raising=False)
    with pytest.raises(RuntimeError, match="D153_LEDGER_LOG"):
        tag_module.Interceptor()
    log = tmp_path / "tag.jsonl"
    monkeypatch.setenv("D153_LEDGER_LOG", str(log))
    tag = tag_module.Interceptor()
    body = {"messages": [{"role": "user", "content": "hi"}], "model": SERVED, "x": [1, {"y": None}]}
    frozen = json.dumps(body, sort_keys=False).encode()
    ctx = InterceptorContext()
    ctx.extra["session_id"] = "abcdef0123456789"
    req = AdapterRequest(method="POST", path="/chat/completions", body=body, ctx=ctx,
                         headers={"x-request-id": "mine", "X-Data-Parallel-Rank": "2", "user-agent": "u"})
    out = asyncio.run(tag.intercept_request(req))
    assert out is req and out.body is body and json.dumps(out.body, sort_keys=False).encode() == frozen
    assert list(out.headers) == ["user-agent", "x-request-id"]
    key = out.headers["x-request-id"]
    assert KEY_RE.match(key) and key.startswith("abcdef0123456789.000001.")
    out2 = asyncio.run(tag.intercept_request(AdapterRequest(method="POST", path="/", body={}, ctx=ctx, headers={})))
    assert out2.headers["x-request-id"].startswith("abcdef0123456789.000002.")
    lines = [json.loads(line) for line in log.read_text().splitlines()]
    assert [line["key"] for line in lines] == [key, out2.headers["x-request-id"]]
    assert set(lines[0]) == {"sid", "key", "t"} and lines[0]["sid"] == "abcdef0123456789"
    with pytest.raises(RuntimeError, match="session"):
        asyncio.run(tag.intercept_request(AdapterRequest(method="POST", path="/", body={},
                                                         ctx=InterceptorContext(), headers={})))
    assert len(log.read_text().splitlines()) == 2
    tag.close()


# ----------------------------------------------------------------- entry


@needs_nel
def test_entry_runs_nel_cli_in_process_from_the_gym_dir(hooks, ledger_env, tmp_path, monkeypatch):
    import nemo_evaluator.cli.main as cli_main

    entry = lib("entry")
    path = generated("swe", "heldout", tmp_path)
    seen = {}

    class FakeCli:
        def main(self, args, prog_name, standalone_mode):
            seen.update(args=args, prog=prog_name, cwd=os.getcwd(), standalone=standalone_mode)
            return 0

    monkeypatch.setattr(cli_main, "cli", FakeCli())
    monkeypatch.chdir(tmp_path)
    saved_path = list(sys.path)
    try:
        assert entry.main(["eval", "run", str(path), "--resume"]) == 0
    finally:
        sys.path[:] = saved_path
    assert seen["args"] == ["eval", "run", str(path.resolve()), "--resume"]
    assert Path(seen["cwd"]).resolve() == (LIB / "gym").resolve() and seen["prog"] == "nel"


def _stage_datasets(tmp_path: Path, key: str) -> Path:
    """Extract one dataset of the vendored task tars as NEL's cache (WP9 layout)."""
    import tarfile

    splits = json.loads(SPLITS.read_text())["datasets"]
    ds = splits[key]
    tar_path = ROOT / "tests" / "assets" / ds["tar"]
    if not tar_path.is_file():
        pytest.skip(f"{tar_path.name} is not in the tree")
    datasets_dir = tmp_path / "harbor_datasets"
    dest = datasets_dir / ds["cache_dir"]
    dest.mkdir(parents=True)
    ids = set(ds["ids"])
    with tarfile.open(tar_path) as tar:
        members = [m for m in tar.getmembers() if key == "tb21" or m.name.split("/", 1)[0] in ids]
        tar.extractall(dest, members=members, filter="data")
    return datasets_dir


@needs_nel
@pytest.mark.parametrize("benchmark,dataset", [("tb", "tb21"), ("swe", "mini")])
@pytest.mark.parametrize("backend_set", [False, True])
def test_entry_end_to_end_reaches_h1_through_the_nel_cli(hooks, ledger_env, tmp_path, monkeypatch, benchmark,
                                                         dataset, backend_set):
    """entry.main runs NeMo Evaluator's real CLI in process on a generated
    config: the adapter proxy starts with the d153 chain, the Harbor dataset
    loads from the local cache, and the orchestrator's sandbox factory is
    H1, which refuses without D153_SANDBOX_CONFIG and otherwise builds the
    backend from the generated docker block (a test backend that stops the
    run there). No socket leaves loopback and no subprocess starts."""
    import socket

    import nemo_evaluator.adapters.proxy as proxy_module

    datasets_dir = _stage_datasets(tmp_path, dataset)
    assets = ROOT / "tests" / "assets" / "harbor"
    for name, value in (("HARBOR_DATASETS_DIR", datasets_dir), ("HARBOR_REGISTRY", assets / "registry.json"),
                        ("HARBOR_REGISTRY_OVERRIDE_DIR", assets / "overrides"),
                        ("HARBOR_TASK_OVERLAY_DIR", assets / "overlays")):
        monkeypatch.setenv(name, str(value))
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    for name in ("NEL_SHARD_IDX", "NEL_TOTAL_SHARDS", "SLURM_ARRAY_TASK_ID", "SLURM_ARRAY_TASK_COUNT"):
        monkeypatch.delenv(name, raising=False)
    entry = lib("entry")
    path = generated(benchmark, dataset, tmp_path)

    blocked, proxies = [], []
    real_getaddrinfo = socket.getaddrinfo

    def guarded_getaddrinfo(host, *args, **kwargs):
        if host not in ("127.0.0.1", "localhost", "::1", None):
            blocked.append(("getaddrinfo", host))
            raise OSError(f"test: {host} is outside loopback")
        return real_getaddrinfo(host, *args, **kwargs)

    def no_process(*args, **kwargs):
        blocked.append(("subprocess", args[:1]))
        raise OSError("test: subprocesses are blocked")

    monkeypatch.setattr(socket, "getaddrinfo", guarded_getaddrinfo)
    monkeypatch.setattr(subprocess, "Popen", no_process)
    original_start = proxy_module.start_adapter_proxy

    def loopback_start(**kwargs):
        proxies.append(kwargs)
        return original_start(**{**kwargs, "port": 0, "listen_host": "127.0.0.1"})

    monkeypatch.setattr(proxy_module, "start_adapter_proxy", loopback_start)
    fake = FakeBackend()
    seen = []

    class StopHere(Exception):
        pass

    class Manager:
        def __init__(self, concurrency, cfg):
            seen.append((concurrency, cfg))
            raise StopHere("d153 test backend reached")

    fake.RsiSandboxManager = Manager
    monkeypatch.setitem(sys.modules, "d153nel.backend", fake)
    if backend_set:
        monkeypatch.setenv("D153_SANDBOX_CONFIG", str(backend_json(tmp_path, benchmark=benchmark)))
    else:
        monkeypatch.delenv("D153_SANDBOX_CONFIG", raising=False)
    monkeypatch.chdir(tmp_path)
    saved_path = list(sys.path)
    try:
        with pytest.raises(SystemExit) as exit_:
            entry.main(["eval", "run", str(path)])
    finally:
        sys.path[:] = saved_path
    assert exit_.value.code == 1
    assert [p["interceptor_specs"][-3]["name"] for p in proxies] == ["d153_ledger_tag"]
    # The only outbound attempt is litellm's remote model cost map at import
    # (design delta D6: it falls back to its bundled copy).
    assert set(blocked) <= {("getaddrinfo", "raw.githubusercontent.com")}
    checkpoint = json.loads((tmp_path / f"out-{benchmark}-{dataset}-0" / "checkpoint.json").read_text())
    error = json.dumps(checkpoint)
    if backend_set:
        assert seen and seen[0][0] == 15 and seen[0][1].benchmark == benchmark
        assert "d153 test backend reached" in error
    else:
        assert not seen and "D153_SANDBOX_CONFIG is not set" in error


@needs_nel
def test_configgen_script_writes_the_same_config(hooks, tmp_path):
    configgen = lib("configgen")
    out = tmp_path / "script-out"
    result = subprocess.run([sys.executable, "-B", str(LIB / "configgen.py"), "--benchmark", "tb", "--dataset", "tb21",
                             "--repeats", "8", "--shard", "0", "--output-dir", str(out)],
                            capture_output=True, text=True, cwd=tmp_path)
    assert result.returncode == 0, result.stderr[-2000:]
    path = Path(json.loads(result.stdout)["config"])
    assert path == (out / configgen.CONFIG_NAME).resolve()
    again = configgen.make_config("tb", "tb21", 8, 0, out, out_path=tmp_path / "again.yaml")
    assert path.read_bytes() == again.read_bytes()


@needs_nel
def test_entry_refuses_pin_drift_before_nel_runs(tmp_path):
    copy_dir = tmp_path / "d153nel"
    shutil.copytree(LIB, copy_dir, ignore=shutil.ignore_patterns("__pycache__"))
    pins = json.loads((copy_dir / "nel-pins.json").read_text())
    rel = "adapters/interceptors/turn_counter.py"
    pins["nel"]["files"][rel] = "0" * 64
    (copy_dir / "nel-pins.json").write_text(json.dumps(pins))
    out = tmp_path / "out"
    config = tmp_path / "c.yaml"
    config.write_text(json.dumps({"_d153": {"generator": "d153nel.configgen"},
                                  "benchmarks": [{"sandbox": {"type": "docker"}}], "output": {"dir": str(out)}}))
    result = subprocess.run([sys.executable, str(copy_dir / "entry.py"), "eval", "run", str(config)],
                            capture_output=True, text=True, cwd=tmp_path)
    assert result.returncode != 0
    assert "PinError" in result.stderr and rel in result.stderr
    assert not out.exists()
