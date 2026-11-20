"""Tests of the Work dev proxy (work package 14, ``environment/tools/dev.py``).

Run from the task root: ``python -m pytest setup/tests/test_dev.py``.

Three groups:

* standard library only: ``--list`` (50 instances, the four sphinx
  instances whose tests reach public hosts noted as graded through the
  recorded web replay, the official settings), refusals (the flags of
  the removed quick mode among them, decision 31), the image gate prefix,
  the staged run directory (tasks, local registry, per call patch overlay,
  pins, backend config with network ``none`` everywhere and the web replay
  directory when a replayed instance is chosen, the staged task copy
  unchanged), the overlay ``solve.sh`` on a scratch git repository, the
  shard environment, result summaries from recorded NeMo Evaluator output
  shapes (with the replay's misses and the official settings), the opt in
  quick runs (their settings, the label that they are not the objective,
  the sampled instances), the locks (a run's own, the optional shared one,
  a killed run's child keeping its own), the held proxy port and the ports
  read back from the log, and that the tool never opens the task's
  ``tests`` directory;
* with NeMo Evaluator 230c8411 and Harbor 0.3.0 importable here (or rerun
  under ``D153_NEL_PYTHON``): the dev configs resolve through NeMo
  Evaluator's own loader to the Judge's chain with only the dev changes,
  the shard entry accepts them, every dev config keeps the official
  limits unless the run asks for a quick run (whose changes it records),
  and the d153 backend built from the dev backend config
  gives network ``none`` to every phase of all 50 instances;
* live, on the M1 rig (``D153_DEV_LIVE=1`` plus the Work endpoint
  ``RSI_SANDBOX_*``, ``D153_LAYERS_DIR``, ``D153_MIRROR_DIR`` and
  ``D153_DEV_ROOT``): ``--patch`` with the gold patch (reward 1) and an
  empty patch (reward 0), ``--rollout`` against the scripted stub model
  of ``setup/m1/stub_model.py`` (reward 1) with the official settings, and (``D153_DEV_LIVE_WEB=1``) ``--patch`` gold and empty on the four
  replayed instances with per test results equal to the online runs of the
  acceptance; every sandbox ``none``.
"""

from __future__ import annotations

import ast
import atexit
import base64
import contextlib
import hashlib
import importlib
import importlib.util
import json
import os
import shutil
import signal
import subprocess
import sys
import tarfile
import textwrap
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
TOOL = ROOT / "environment" / "tools" / "dev.py"
LIB = ROOT / "environment" / "tools" / "d153nel"
DEV_JSONL = ROOT / "environment" / "dev.jsonl"
MINI_TAR = ROOT / "environment" / "swebench" / "mini.tar"
WORK_PINS = ROOT / "environment" / "swebench" / "images.json"
M1 = ROOT / "setup" / "m1"
NETWORK = {"sphinx-doc__sphinx-7985", "sphinx-doc__sphinx-10435", "sphinx-doc__sphinx-8269",
           "sphinx-doc__sphinx-8475"}
WEB = ROOT / "environment" / "web-replay"
WEB_NOTE = ("graded in Work through a recorded web replay of its network tests; a request outside the recording "
            "gets a fixed error (status 502)")
UNGRADEABLE = "not gradeable in Work: its tests need the network and Work sandboxes have none"
NO_REPLAY = "not gradeable in Work: its tests need the network and no recorded web replay of them is available here"
OFFICIAL_LINE = ("official settings (the Judge's): max_iterations 200, run_timeout 10800 s, cmd_timeout 1800 s, "
                 "verify_timeout 3000 s; every dev run uses them unless you ask for a quick run")
REMOVED = ("the verify timeout is each task's own (3000 s, its task.toml) and is not changed; --max-iterations, "
           "--run-timeout, --cmd-timeout and --quick set the agent's limits of a quick run")
SWE_TASK = "django__django-12050"
GATE = "gate.example/k3y0"
NEL_OK = all(importlib.util.find_spec(m) is not None for m in ("nemo_evaluator", "harbor", "yaml"))
needs_nel = pytest.mark.skipif(not NEL_OK, reason="NeMo Evaluator 230c8411, Harbor 0.3.0 and PyYAML are not "
                                                  "importable here (use the NEL venv, or set D153_NEL_PYTHON)")
LIVE = os.environ.get("D153_DEV_LIVE") == "1"
needs_live = pytest.mark.skipif(not LIVE, reason="live dev proxy test: set D153_DEV_LIVE=1 on the M1 rig")
ENV = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}


def load_dev():
    """dev.py as a module under a name no other test uses."""
    name = "d153_dev_tool"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, TOOL)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def dev():
    """dev.py with its own d153nel package: another copy loaded by an
    earlier test file (the byte equal Judge copy) is set aside meanwhile."""
    saved = {k: v for k, v in sys.modules.items() if k == "d153nel" or k.startswith("d153nel.")}
    pkg = saved.get("d153nel")
    foreign = pkg is not None and [Path(p).resolve() for p in getattr(pkg, "__path__", [])] != [LIB.resolve()]
    if foreign:
        for key in saved:
            del sys.modules[key]
    try:
        yield load_dev()
    finally:
        if foreign:
            for key in [k for k in sys.modules if k == "d153nel" or k.startswith("d153nel.")]:
                del sys.modules[key]
            sys.modules.update(saved)


def run_tool(*args, env=None, timeout=120):
    return subprocess.run([sys.executable, "-B", str(TOOL), *args], capture_output=True, text=True,
                          env={**ENV, **(env or {})}, timeout=timeout, cwd=str(ROOT))


def rows():
    return [json.loads(line) for line in DEV_JSONL.read_text().splitlines() if line.strip()]


# The --list command.


def replayed():
    """The rows graded through the web replay: network tests, Work gradeable."""
    return {r["instance_id"] for r in rows() if r["verify_network"] != "none" and r["work_gradeable"]}


def test_list_shows_50_gradeable_with_the_web_replay_noted():
    result = run_tool("--list")
    assert result.returncode == 0, result.stderr
    lines = result.stdout.splitlines()
    assert len(lines) == 50
    ids = [line.split("\t")[0] for line in lines]
    assert ids == [r["instance_id"] for r in rows()]
    noted = dict(line.split("\t") for line in lines if "\t" in line)
    assert set(noted) == NETWORK
    for iid, note in noted.items():
        assert note == (WEB_NOTE if iid in replayed() else UNGRADEABLE), iid
    assert replayed() == NETWORK  # all four reproduced on the rig (environment/web-replay/acceptance.json)
    assert "50 mini instances, 50 gradeable in Work (4 through a recorded web replay)" in result.stderr
    assert OFFICIAL_LINE in result.stderr


def test_list_without_the_replay_files_marks_the_four(tmp_path):
    (tmp_path / "web").mkdir()
    result = run_tool("--list", env={"D153_WEB_REPLAY_DIR": str(tmp_path / "web")})
    assert result.returncode == 2 and "has no index.json" in result.stderr
    index = json.loads((WEB / "index.json").read_text())
    index["instances"] = {k: v for k, v in index["instances"].items() if k != "sphinx-doc__sphinx-8269"}
    (tmp_path / "web" / "index.json").write_text(json.dumps(index))
    for entry in index["instances"].values():
        shutil.copy(WEB / entry["file"], tmp_path / "web" / entry["file"])
    result = run_tool("--list", env={"D153_WEB_REPLAY_DIR": str(tmp_path / "web")})
    assert result.returncode == 0, result.stderr
    noted = dict(line.split("\t") for line in result.stdout.splitlines() if "\t" in line)
    assert noted["sphinx-doc__sphinx-8269"] == NO_REPLAY
    assert "49 gradeable in Work (3 through a recorded web replay)" in result.stderr


def test_web_replay_lookup_finds_the_task_image_copy(dev, tmp_path, monkeypatch):
    """In the task image dev.py sits in /opt/task-tools and the replays in
    /opt/d153/web-replay (the Dockerfile's COPY): the lookup ends there."""
    copies = [line.split()[1:] for line in (ROOT / "environment" / "Dockerfile").read_text().splitlines()
              if line.startswith("COPY ") and line.split()[1:2] == ["web-replay/"]]
    assert [dst.rstrip("/") for _src, dst in copies] == [dev.DEFAULT_WEB_REPLAY] == ["/opt/d153/web-replay"]
    monkeypatch.delenv("D153_WEB_REPLAY_DIR", raising=False)
    monkeypatch.delenv("D153_DEV_ASSETS", raising=False)
    image_tools = tmp_path / "opt" / "task-tools"
    image_tools.mkdir(parents=True)
    monkeypatch.setattr(dev, "HERE", image_tools)
    monkeypatch.setattr(dev, "DEFAULT_WEB_REPLAY", str(tmp_path / "absent"))
    assert dev.web_replay_dir() is None
    image_copy = tmp_path / "opt" / "d153" / "web-replay"
    shutil.copytree(WEB, image_copy)
    monkeypatch.setattr(dev, "DEFAULT_WEB_REPLAY", str(image_copy))
    assert dev.web_replay_dir() == image_copy.resolve()
    assert dev.replayed_ids(dev.web_replay_dir()) == NETWORK
    assert sum(i.gradeable for i in dev.load_instances(DEV_JSONL)) == 50
    beside = image_tools / "web-replay"  # a copy beside the tool wins over the image default
    shutil.copytree(WEB, beside)
    assert dev.web_replay_dir() == beside.resolve()


@pytest.mark.parametrize("text", ["[]", "not json", '{"kind": "d153-web-replay-index", "instances": []}',
                                  '{"kind": "d153-web-replay-index", "instances": {"a": "a.json"}}',
                                  '{"kind": "other", "instances": {}}'])
def test_a_malformed_replay_index_is_refused(dev, tmp_path, text):
    (tmp_path / "index.json").write_text(text)
    with pytest.raises(dev.DevError, match="index"):
        dev.replayed_ids(tmp_path)


def test_list_json():
    result = run_tool("--list", "--json")
    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    assert len(data) == 50
    assert {d["instance_id"] for d in data if d["web_replay"]} == replayed() == NETWORK
    assert all(d["gradeable"] for d in data)
    assert all(d["reason"] is None for d in data if d["gradeable"])
    assert all((d["note"] == WEB_NOTE) is d["web_replay"] for d in data)
    assert {d["repo"] for d in data} == {"django/django", "sphinx-doc/sphinx"}


def test_list_follows_dev_jsonl(tmp_path):
    changed = []
    for row in rows():
        if row["instance_id"] == "django__django-11790":
            row["work_gradeable"] = False
        if row["instance_id"] == "django__django-11815":
            row["verify_network"] = "public"
        changed.append(json.dumps(row))
    (tmp_path / "dev.jsonl").write_text("\n".join(changed) + "\n")
    result = run_tool("--list", env={"D153_DEV_ASSETS": str(tmp_path)})
    assert result.returncode == 0, result.stderr
    marked = {line.split("\t")[0] for line in result.stdout.splitlines() if "\t" in line}
    assert marked == NETWORK | {"django__django-11790", "django__django-11815"}


def test_list_refuses_a_wrong_row_count(tmp_path):
    (tmp_path / "dev.jsonl").write_text("\n".join(json.dumps(r) for r in rows()[:49]) + "\n")
    result = run_tool("--list", env={"D153_DEV_ASSETS": str(tmp_path)})
    assert result.returncode == 2
    assert "expected 50 mini instances, found 49" in result.stderr


def test_work_inputs_agree():
    ids = {r["instance_id"] for r in rows()}
    pins = json.loads(WORK_PINS.read_text())
    with tarfile.open(MINI_TAR) as archive:
        tasks = {m.name.split("/", 1)[0] for m in archive.getmembers()}
    assert ids == set(pins) == tasks and len(ids) == 50
    assert NETWORK <= ids
    assert {p["kind"] for p in pins.values()} == {"swe"}


# Never reads the tests directory.

AUDIT = textwrap.dedent("""
    import os, sys
    _roots = tuple(os.environ["D153_TEST_FORBIDDEN"].split(os.pathsep))
    _log = os.environ["D153_TEST_AUDIT_LOG"]
    def _hook(event, args):
        if event in ("open", "os.listdir", "os.scandir", "os.stat") and args and isinstance(args[0], (str, bytes, os.PathLike)):
            path = os.path.abspath(os.fsdecode(args[0]))
            if any(path == r or path.startswith(r + os.sep) for r in _roots):
                with open(_log, "a") as stream:
                    stream.write(event + " " + path + "\\n")
    sys.addaudithook(_hook)
""")


def audited_env(tmp_path):
    site = tmp_path / "audit"
    site.mkdir()
    (site / "sitecustomize.py").write_text(AUDIT)
    log = tmp_path / "audit.log"
    forbidden = os.pathsep.join([str(ROOT / "tests"), "/tests"])
    return {"PYTHONPATH": str(site), "D153_TEST_FORBIDDEN": forbidden, "D153_TEST_AUDIT_LOG": str(log)}, log


def test_the_audit_hook_sees_a_read_of_the_tests_directory(tmp_path):
    env, log = audited_env(tmp_path)
    target = ROOT / "tests" / "no-such-file"
    code = f"import os\ntry:\n    open({str(target)!r})\nexcept OSError:\n    pass\nos.listdir({str(ROOT)!r})\n"
    result = subprocess.run([sys.executable, "-B", "-c", code], capture_output=True, text=True, env={**ENV, **env})
    assert result.returncode == 0, result.stderr
    assert log.read_text().splitlines() == [f"open {target}"]


def test_list_never_opens_the_tests_directory(tmp_path):
    env, log = audited_env(tmp_path)
    result = run_tool("--list", env=env)
    assert result.returncode == 0, result.stderr
    assert not log.exists() or log.read_text() == ""


def test_prepare_never_opens_the_tests_directory(tmp_path):
    env, log = audited_env(tmp_path)
    code = textwrap.dedent(f"""
        import importlib.util, json, sys
        from pathlib import Path
        spec = importlib.util.spec_from_file_location("d153_dev_tool", {str(TOOL)!r})
        dev = importlib.util.module_from_spec(spec); sys.modules["d153_dev_tool"] = dev; spec.loader.exec_module(dev)
        inst = dev.load_instances()
        run = dev.Run(Path({str(tmp_path / 'run')!r}), "patch", [{SWE_TASK!r}])
        run.root.mkdir()
        pins = json.loads(dev.asset("swebench/images.json").read_text())
        dev.prepare(run, mini_tar=dev.asset("swebench/mini.tar"), pins=pins, prefix={GATE!r},
                    layers_dir="/opt/d153/layers", mirror_dir="/opt/d153/pymirror", patch=b"")
        print("ok")
    """)
    result = subprocess.run([sys.executable, "-B", "-c", code], capture_output=True, text=True,
                            env={**ENV, **env}, cwd=str(tmp_path))
    assert result.returncode == 0 and result.stdout.strip() == "ok", result.stderr
    assert not log.exists() or log.read_text() == ""


def test_no_tests_paths_in_the_tool():
    tree = ast.parse(TOOL.read_text())
    literals = [n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)]
    for text in literals:
        assert "tests/assets" not in text and not text.startswith("/tests") and "tests/d153nel" not in text, text
    # Work visible inputs only: dev.jsonl and the mini pins and tasks beside it.
    assert {t for t in literals if t.startswith("swebench/")} == {"swebench/images.json", "swebench/mini.tar"}


# Selection and refusals.


def test_select(dev):
    instances = dev.load_instances(DEV_JSONL)
    assert len(dev.select(instances, ["all"], allow_ungradeable=True)) == 50
    assert {i.instance_id for i in instances if i.web_replay} == NETWORK
    with pytest.raises(dev.DevError, match="not one of the 50"):
        dev.select(instances, ["django__django-1"], allow_ungradeable=True)
    without = dev.load_instances(DEV_JSONL, replay_dir=None)
    assert len(dev.select(without, ["all"], allow_ungradeable=True)) == 46
    assert {i.reason for i in without if not i.gradeable} == {NO_REPLAY}
    with pytest.raises(dev.DevError, match="no recorded web replay"):
        dev.select(without, ["sphinx-doc__sphinx-8269"], allow_ungradeable=False)
    chosen = dev.select(instances, [SWE_TASK, "sphinx-doc__sphinx-8475", SWE_TASK], allow_ungradeable=False)
    assert [c.instance_id for c in chosen] == [SWE_TASK, "sphinx-doc__sphinx-8475"]


def test_a_row_marked_not_gradeable_stays_so(dev, tmp_path):
    changed = []
    for row in rows():
        if row["instance_id"] == "sphinx-doc__sphinx-7985":
            row["work_gradeable"] = False
        changed.append(json.dumps(row))
    (tmp_path / "dev.jsonl").write_text("\n".join(changed) + "\n")
    inst = {i.instance_id: i for i in dev.load_instances(tmp_path / "dev.jsonl")}
    assert not inst["sphinx-doc__sphinx-7985"].gradeable and inst["sphinx-doc__sphinx-7985"].reason == UNGRADEABLE
    assert not inst["sphinx-doc__sphinx-7985"].web_replay and inst["sphinx-doc__sphinx-8475"].web_replay


@pytest.mark.parametrize("args, message", [
    (["--rollout", "--instance", SWE_TASK], "needs --model-url"),
    (["--rollout", "--model-url", "http://127.0.0.1:9/v1"], "needs --instance"),
    (["--rollout", "--instance", SWE_TASK, "--model-url", "http://127.0.0.1:9/v1", "--repeats", "0"], "--repeats"),
    (["--rollout", "--instance", SWE_TASK, "--model-url", "http://127.0.0.1:9/v1", "--concurrency", "0"],
     "--concurrency"),
    (["--rollout", "--instance", SWE_TASK, "--model-url", "http://127.0.0.1:9/v1", "--api-key-env",
      "D153_TEST_UNSET_KEY"], "the variable is not set"),
    (["--patch", "/nonexistent.diff", "--instance", SWE_TASK], "not a file"),
    (["--patch", "/dev/null", "--instance", SWE_TASK, "--instance", "django__django-11790"], "exactly one"),
    (["--patch", "/dev/null", "--instance", "all"], "exactly one"),
    (["--patch", "/dev/null", "--instance", "nope"], "not one of the 50"),
])
def test_cli_refusals(args, message):
    result = run_tool(*args, env={"D153_TEST_UNSET_KEY": ""})
    assert result.returncode == 2
    assert message in result.stderr


ROLLOUT = ["--rollout", "--instance", SWE_TASK, "--model-url", "http://127.0.0.1:9/v1"]
PATCH = ["--patch", "/dev/null", "--instance", SWE_TASK]


@pytest.mark.parametrize("args", [
    ROLLOUT + ["--verify-timeout", "600"],
    PATCH + ["--verify-timeout", "600"],
    ROLLOUT + ["--verify-timeout"],  # with or without a value
    ["--verify-timeout=600"],  # before the missing mode is reported
])
def test_the_verify_timeout_flag_is_refused(args):
    """The verify timeout is each task's own: the one flag still refused at
    once with the reason, and nothing runs."""
    result = run_tool(*args)
    assert result.returncode == 2 and result.stdout == ""
    assert result.stderr == f"dev.py: --verify-timeout: {REMOVED}\n"


@pytest.mark.parametrize("extra", [["--quick"], ["--max-iterations", "50"], ["--run-timeout=1800"],
                                   ["--cmd-timeout", "900"], ["--sample", "5"], ["--qui"]])
def test_quick_flags_apply_to_rollouts_only(extra):
    result = run_tool(*PATCH, *extra)
    assert result.returncode == 2 and result.stdout == ""
    assert "apply to --rollout" in result.stderr


@pytest.mark.parametrize("args, message", [
    (ROLLOUT + ["--max-iterations", "0"], "--max-iterations must be a positive integer"),
    (ROLLOUT + ["--run-timeout", "-5"], "--run-timeout must be a positive integer"),
    (ROLLOUT + ["--seed", "3"], "give --sample too"),
    (["--rollout", "--model-url", "http://127.0.0.1:9/v1", "--sample", "0"], "--sample must be at least 1"),
])
def test_quick_flag_refusals(args, message):
    result = run_tool(*args)
    assert result.returncode == 2 and message in result.stderr


def test_every_run_records_its_settings(dev):
    """By default a run records the official settings (a fresh copy each
    time); a quick run records its own, ``official`` false and the label
    that it is not the objective."""
    record = dev.settings_record()
    assert record == {"official": True, "settings": dev.OFFICIAL_SETTINGS}
    record["settings"]["max_iterations"] = 1
    assert dev.OFFICIAL_SETTINGS["max_iterations"] == 200 and dev.settings_record()["settings"]["max_iterations"] == 200
    assert dev.run_settings() == dev.OFFICIAL_SETTINGS and dev.settings_record(dev.run_settings())["official"] is True
    quick = dev.run_settings(quick=True)
    assert quick == {"max_iterations": 100, "run_timeout": 5400, "cmd_timeout": 1800, "verify_timeout": 3000}
    assert dev.run_settings(quick=True, max_iterations=50) == {**quick, "max_iterations": 50}
    assert dev.run_settings(cmd_timeout=900) == {**dev.OFFICIAL_SETTINGS, "cmd_timeout": 900}
    # a value equal to the official one is no change
    assert dev.settings_record(dev.run_settings(max_iterations=200))["official"] is True
    record = dev.settings_record(quick)
    assert record["official"] is False and record["settings"] == quick
    assert record["not_objective"].startswith("quick run, not the objective: it ran max_iterations 100, "
                                              "run_timeout 5400, so its resolve rate")
    assert "never use it as the dev gate" in record["not_objective"]
    sampled = dev.settings_record(None, {"n": 10, "seed": 7})
    assert sampled["official"] is False and sampled["sample"] == {"n": 10, "seed": 7}
    assert "a random sample of 10 instances (seed 7)" in sampled["not_objective"]
    with pytest.raises(dev.DevError, match="positive integer"):
        dev.run_settings(run_timeout=0)
    assert dev.REMOVED_FLAGS == ("--verify-timeout",)
    shown = run_tool("--help")
    flat = " ".join(shown.stdout.split())
    assert shown.returncode == 0 and "--verify-timeout" not in shown.stdout
    for flag in ("--quick", "--max-iterations", "--run-timeout", "--cmd-timeout", "--sample", "--seed"):
        assert flag in flat, flag
    assert "never the dev gate" in flat


def _raw_config(max_concurrent=15, sandbox=15):
    return {"benchmarks": [{"solver": {"agent_kwargs": {"max_iterations": 200}, "run_timeout": 10800,
                                       "cmd_timeout": 1800},
                            "max_concurrent": max_concurrent, "sandbox": {"concurrency": sandbox}}],
            "services": {"s": {"proxy": {"interceptors": [{"name": "turn_counter",
                                                            "config": {"max_turns": 200}}]}}}}


def test_apply_settings(dev):
    raw = _raw_config()
    assert dev.apply_settings(raw, "s", dev.run_settings()) == [] and raw == _raw_config()
    changes = dev.apply_settings(raw, "s", dev.run_settings(quick=True, cmd_timeout=600))
    solver = raw["benchmarks"][0]["solver"]
    assert solver == {"agent_kwargs": {"max_iterations": 100}, "run_timeout": 5400, "cmd_timeout": 600}
    assert raw["services"]["s"]["proxy"]["interceptors"][0]["config"]["max_turns"] == 100
    assert changes == ["benchmarks.0.solver.agent_kwargs.max_iterations and the turn counter's max_turns: 100 "
                       "(quick run)", "benchmarks.0.solver.run_timeout: 5400 (quick run)",
                       "benchmarks.0.solver.cmd_timeout: 600 (quick run)"]
    with pytest.raises(dev.DevError):  # the official recipe check still refuses the changed config
        dev.check_official(raw, "s")
    with pytest.raises(dev.DevError, match="verify timeout"):
        dev.apply_settings(_raw_config(), "s", {**dev.OFFICIAL_SETTINGS, "verify_timeout": 600})


def test_sample_instances(dev):
    chosen = dev.select(dev.load_instances(DEV_JSONL), ["all"], allow_ungradeable=True)
    first = dev.sample_instances(chosen, 10, 7)
    assert len(first) == 10 and first == dev.sample_instances(chosen, 10, 7)
    assert first == [i for i in chosen if i in first]  # in their listed order
    assert first != dev.sample_instances(chosen, 10, 8)
    assert dev.sample_instances(chosen, 500, 1) == chosen
    with pytest.raises(dev.DevError):
        dev.sample_instances(chosen, 0, 1)


def test_official_settings_are_the_judges(dev):
    """m6 of readiness B: the official settings are the Judge's
    OFFICIAL_LIMITS plus the mini tasks' own verify timeout. Every Judge
    round, the pilot rounds included, runs with them, and since decision 31
    every dev run does too."""
    sys.path.insert(0, str(ROOT / "tests"))
    try:
        shards = importlib.import_module("shards")
    finally:
        sys.path.remove(str(ROOT / "tests"))
    verify = dev.OFFICIAL_SETTINGS["verify_timeout"]
    assert dev.OFFICIAL_SETTINGS == {**shards.OFFICIAL_LIMITS, "verify_timeout": verify}
    # the verify timeout is every mini task's own
    import tomllib

    with tarfile.open(MINI_TAR) as tar:
        own = {tomllib.loads(tar.extractfile(m).read().decode())["verifier"]["timeout_sec"]
               for m in tar.getmembers() if m.name.endswith("/task.toml")}
    assert own == {verify}
    # the instruction names these values
    flat = " ".join((ROOT / "instruction.md").read_text().split())
    assert "(200 iterations, 10800 s per instance, 1800 s per command, the verify's 3000 s)" in flat


def test_without_the_nel_venv_it_says_so(tmp_path):
    patch = tmp_path / "p.diff"
    patch.write_text("")
    probe = subprocess.run([sys.executable, "-c", "import nemo_evaluator"], capture_output=True)
    if probe.returncode == 0:
        pytest.skip("this interpreter has NeMo Evaluator")
    result = run_tool("--patch", str(patch), "--instance", SWE_TASK,
                      env={"D153_NEL_PYTHON": str(tmp_path / "missing-python")})
    assert result.returncode == 2
    assert "NeMo Evaluator is not importable here" in result.stderr


def test_mutually_exclusive_modes():
    result = run_tool("--list", "--rollout")
    assert result.returncode == 2 and "not allowed with" in result.stderr


# Model server.


@pytest.mark.parametrize("url, base, chat", [
    ("http://127.0.0.1:8001", "http://127.0.0.1:8001/v1", "http://127.0.0.1:8001/v1/chat/completions"),
    ("http://127.0.0.1:8001/v1/", "http://127.0.0.1:8001/v1", "http://127.0.0.1:8001/v1/chat/completions"),
    ("http://localhost:9/v1/chat/completions", "http://localhost:9/v1", "http://localhost:9/v1/chat/completions"),
    ("https://gw.example/teacher/glm-5.3/v1", "https://gw.example/teacher/glm-5.3/v1",
     "https://gw.example/teacher/glm-5.3/v1/chat/completions"),
])
def test_model_urls(dev, url, base, chat):
    assert dev.model_urls(url) == (base, chat)


def test_model_urls_refuse(dev):
    for bad in ("ftp://x/v1", "127.0.0.1:8000", "http:///v1"):
        with pytest.raises(dev.DevError):
            dev.model_urls(bad)


class _Models(BaseHTTPRequestHandler):
    models = ["cand"]
    seen: list = []

    def do_GET(self):
        type(self).seen.append((self.path, self.headers.get("Authorization")))
        body = json.dumps({"object": "list", "data": [{"id": m} for m in self.models]}).encode()
        self.send_response(200 if self.path == "/v1/models" else 404)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@contextlib.contextmanager
def serve(handler):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()


def test_probe_model(dev):
    _Models.seen = []
    with serve(_Models) as port:
        assert dev.probe_model(f"http://127.0.0.1:{port}/v1", "secret") == ["cand"]
    assert _Models.seen == [("/v1/models", "Bearer secret")]
    with pytest.raises(dev.DevError, match="start it first"):
        dev.probe_model("http://127.0.0.1:9/v1", timeout=2)


def test_probe_model_never_uses_a_proxy(dev, monkeypatch):
    """NeMo Evaluator reaches the model server without a proxy, so the probe
    does too, also for a server that is not on loopback."""
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    seen = []
    real = dev.urllib.request.build_opener

    def build_opener(*handlers):
        seen.append(handlers)
        return real(*handlers)

    monkeypatch.setattr(dev.urllib.request, "build_opener", build_opener)
    with pytest.raises(dev.DevError):
        dev.probe_model("http://gw.invalid/v1", timeout=2)
    assert len(seen) == 1 and len(seen[0]) == 1
    handler = seen[0][0]
    assert isinstance(handler, dev.urllib.request.ProxyHandler) and handler.proxies == {}


def test_served_model(dev, capsys):
    _Models.models = ["a", "b"]
    try:
        with serve(_Models) as port:
            base = f"http://127.0.0.1:{port}/v1"
            with pytest.raises(dev.DevError, match="several models"):
                dev.served_model(base, None, None)
            assert dev.served_model(base, "b", None) == "b"
            assert dev.served_model(base, "c", None) == "c"
            assert "is not listed" in capsys.readouterr().err
    finally:
        _Models.models = ["cand"]
    with pytest.raises(dev.DevError, match="start it first"):
        dev.served_model("http://127.0.0.1:9/v1", "named", None)
    old = dev.probe_model
    dev.probe_model = lambda base, key, timeout=15.0: (_ for _ in ()).throw(dev.DevError("no /models here"))
    try:
        with pytest.raises(dev.DevError, match="no /models here"):
            dev.served_model("https://gw.example/teacher/glm-5.3/v1", None, "k")
        assert dev.served_model("https://gw.example/teacher/glm-5.3/v1", "glm-5.3", "k") == "glm-5.3"
    finally:
        dev.probe_model = old
    assert "continuing with --model-name glm-5.3" in capsys.readouterr().err


# Image gate.


def test_image_prefix(dev):
    pinned = ["mirror.gcr.io/swebench/a@sha256:" + "0" * 64]
    assert dev.image_prefix(pinned, GATE, ["gate.example"]) == GATE
    assert dev.image_prefix(pinned, None, ["gate.example"]) == "gate.example"
    assert dev.image_prefix(pinned, None, ["docker.io", "mirror.gcr.io"]) is None
    assert dev.image_prefix(pinned, "direct", ["mirror.gcr.io"]) is None
    with pytest.raises(dev.DevError, match="does not list"):
        dev.image_prefix(pinned, "direct", ["gate.example"])
    with pytest.raises(dev.DevError, match="set D153_IMAGE_GATE"):
        dev.image_prefix(pinned, None, ["a.example", "b.example"])
    with pytest.raises(dev.DevError, match="lists no registry"):
        dev.image_prefix(pinned, None, [])
    with pytest.raises(dev.DevError, match="does not list"):
        dev.image_prefix(pinned, "other.example", ["gate.example"])
    for bad in ("https://gate.example", "Gate.example", "gate.example/", "gate.example/a/b",
                "gate.example/k@x"):
        with pytest.raises(dev.DevError, match="is not <gate host>"):
            dev.image_prefix(pinned, bad, None)


# Rollout concurrency: the recipe's 15 clamped to the free Work sandboxes.


def _grant(envs=None, containers=None, live=0, containers_live=None):
    limits = {k: v for k, v in (("max_envs_live", envs), ("max_containers_live", containers)) if v is not None}
    usage = {"envs_live": live, "containers_live": live if containers_live is None else containers_live}
    return {"registries": ["gate.example"], "limits": limits, "usage": usage}


def _work_grant_of_the_policy():
    """The live caps of the operator policy's Work grant, as the endpoint's
    capabilities report them (environments.limits), with nothing live."""
    import tomllib

    work = tomllib.loads((ROOT / "operator-policy.daytona.toml").read_text())["environments"]["work"]
    return _grant(work["max_envs_live"], work["max_containers_live"])


def test_rollout_concurrency_default_is_the_free_sandboxes(dev):
    # the Work grant of this task with nothing live: every sandbox of its live cap
    cap = _work_grant_of_the_policy()["limits"]["max_envs_live"]
    value, note = dev.rollout_concurrency(None, _work_grant_of_the_policy())
    assert value == cap
    assert note == (f"concurrency {cap}: the {cap} sandboxes free of the grant's {cap} live cap (0 live now; at "
                    "least 1); --concurrency N sets another value")
    # a grant of 12 live (P2's cap) gives 12
    assert dev.rollout_concurrency(None, _grant(12, 12))[0] == 12
    # sandboxes the agent already holds are not free
    assert dev.rollout_concurrency(None, _grant(12, 12, live=5))[0] == 7
    assert dev.rollout_concurrency(None, _grant(12, 12, live=3, containers_live=4))[0] == 8
    # never below 1, even with every sandbox in use (the run then waits for room)
    assert dev.rollout_concurrency(None, _grant(12, 12, live=12))[0] == 1
    assert dev.rollout_concurrency(None, _grant(12, 12, live=40))[0] == 1
    # the smaller live cap counts
    assert dev.rollout_concurrency(None, _grant(12, 9))[0] == 9
    assert dev.rollout_concurrency(None, _grant(None, 6))[0] == 6
    # a grant with room for more than the recipe's 15 fills it
    value, note = dev.rollout_concurrency(None, _grant(96, 96, live=6))
    assert value == 90 > dev.RECIPE_CONCURRENCY and "the 90 sandboxes free of the grant's 96 live cap" in note
    # no live cap named (or a malformed one): the recipe's value, and the note says why
    for grant in ({}, {"limits": None}, _grant(0, 0), {"limits": {"max_envs_live": "12"}},
                  {"limits": {"max_envs_live": True}}):
        value, note = dev.rollout_concurrency(None, grant)
        assert value == 15 and "names no live cap" in note, grant


def test_rollout_concurrency_from_the_harness_grant(dev):
    """The Work grant resolved by the bundled harness from this task's
    request and the operator policy, shaped as the endpoint's capabilities
    report it (rsi_harness/runtime/sandbox_envs.py: environments.limits is
    the grant without network, pull, registries, build and allowlist)."""
    import tomllib

    src = ROOT.parent / "RSI-Harness" / "src"
    if str(src) not in sys.path:
        sys.path.insert(0, str(src))
    try:
        policy_mod = importlib.import_module("rsi_harness.runtime.sandbox_policy")
    except Exception as error:  # noqa: BLE001
        pytest.skip(f"the bundled harness is not importable here: {error}")
    task = tomllib.loads((ROOT / "task.toml").read_text())
    request = policy_mod.parse_sandbox_task(task["metadata"]["rsi_harness"]["sandbox"])
    policy = policy_mod.load_sandbox_policy(ROOT / "operator-policy.daytona.toml")
    work = policy_mod.resolve_env_grant(request, policy, {}, 1, 1).environments.work
    environments = {
        "registries": list(work.registries),
        "limits": work.model_dump(mode="json", exclude={"network", "pull", "registries", "build", "allowlist"}),
        "usage": {"envs_live": 0, "containers_live": 0},
    }
    cap = environments["limits"]["max_envs_live"]
    assert dev.free_sandboxes(environments) == (cap, cap, 0)
    assert dev.rollout_concurrency(None, environments)[0] == cap
    environments["usage"] = {"envs_live": cap - 10, "containers_live": cap - 10}
    assert dev.rollout_concurrency(None, environments)[0] == 10


def test_rollout_concurrency_keeps_a_requested_value(dev):
    grant = _work_grant_of_the_policy()
    cap = grant["limits"]["max_envs_live"]  # 96 since decision 38 (40 before)
    assert dev.rollout_concurrency(3, grant) == (3, "concurrency 3 (--concurrency)")
    assert dev.rollout_concurrency(cap, grant) == (cap, f"concurrency {cap} (--concurrency)")
    value, note = dev.rollout_concurrency(cap + 2, grant)
    assert value == cap + 2 and f"more than the {cap} sandboxes free" in note and "wait for room, up to 3600 s" in note
    value, note = dev.rollout_concurrency(4, _grant(12, 12, live=10))
    assert value == 4 and "more than the 2 sandboxes free" in note
    assert dev.rollout_concurrency(20, {}) == (20, "concurrency 20 (--concurrency)")


def test_free_sandboxes(dev):
    assert dev.free_sandboxes(_grant(12, 12)) == (12, 12, 0)
    assert dev.free_sandboxes(_grant(12, 12, live=13)) == (0, 12, 13)
    assert dev.free_sandboxes({"limits": {"max_envs_live": 12}, "usage": {"envs_live": -1}}) == (12, 12, 0)
    assert dev.free_sandboxes({"limits": {"max_envs_live": 12}}) == (12, 12, 0)
    assert dev.free_sandboxes({"limits": {}}) is None


def test_concurrency_constants_match_the_recipe_and_the_backend():
    """The recipe value dev.py clamps is the Judge's (tests/shards.py), and
    the wait it names is the backend's own quota wait default."""
    import ast
    import re

    shards = (ROOT / "tests" / "shards.py").read_text()
    assert int(re.search(r"^RECIPE_CONCURRENCY = (\d+)$", shards, re.M).group(1)) == 15
    tool = ast.parse(TOOL.read_text())
    consts = {n.targets[0].id: ast.literal_eval(n.value) for n in tool.body
              if isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name)
              and n.targets[0].id in ("RECIPE_CONCURRENCY", "QUOTA_WAIT_SEC")}
    assert consts == {"RECIPE_CONCURRENCY": 15, "QUOTA_WAIT_SEC": 3600}
    backend = ast.parse((LIB / "backend.py").read_text())
    config = next(n for n in backend.body if isinstance(n, ast.ClassDef) and n.name == "BackendConfig")
    wait = next(n for n in config.body if isinstance(n, ast.AnnAssign) and getattr(n.target, "id", "") == "quota_wait_sec")
    assert ast.literal_eval(wait.value) == consts["QUOTA_WAIT_SEC"]
    # dev runs keep the backend's default (backend_config sets no quota wait)
    assert "quota_wait_sec" not in TOOL.read_text().split("def backend_config", 1)[1].split("\ndef ", 1)[0]


def test_check_official_refuses_another_recipe_concurrency(dev):
    raw = _raw_config
    dev.check_official(raw(), "s")
    for bad in (raw(12, 15), raw(15, 12), raw(None, 15)):
        with pytest.raises(dev.DevError, match="the recipe's concurrency"):
            dev.check_official(bad, "s")


def test_help_says_how_the_default_concurrency_is_chosen():
    result = run_tool("--help")
    flat = " ".join(result.stdout.split())
    assert result.returncode == 0
    assert ("default: the sandboxes your grant has free when the run starts, at least 1, or the recipe's 15 when "
            "the grant names no live cap") in flat


def test_gated_pins(dev):
    pins = json.loads(WORK_PINS.read_text())
    out = dev.gated_pins(pins, [SWE_TASK, "sphinx-doc__sphinx-8035"], GATE)
    assert set(out) == {SWE_TASK, "sphinx-doc__sphinx-8035"}
    for task, entry in out.items():
        assert entry["ref"] == f"{GATE}/{pins[task]['ref']}"
        assert entry["ref"].endswith("@" + pins[task]["index_digest"])
        assert entry["upstream"] == {"ref": pins[task]["ref"]}
        assert {k: v for k, v in entry.items() if k not in ("ref", "upstream")} == \
               {k: v for k, v in pins[task].items() if k not in ("ref", "upstream")}
    table = dev._lib_module("pins").PinTable.from_mapping(out)
    assert table.for_spec(f"nel-harbor/swebench-verified-mini_1.0/{SWE_TASK}:0123456789ab").task == SWE_TASK
    assert dev.gated_pins(pins, [SWE_TASK], None)[SWE_TASK]["ref"] == pins[SWE_TASK]["ref"]
    with pytest.raises(dev.DevError, match="no SWE image pin"):
        dev.gated_pins(pins, ["missing-task"], GATE)


# Run directory.


def prepare(dev, root, mode, tasks, patch=None, prefix=GATE):
    run = dev.Run(root, mode, tasks)
    root.mkdir(parents=True)
    pins = json.loads(WORK_PINS.read_text())
    paths = dev.prepare(run, mini_tar=MINI_TAR, pins=pins, prefix=prefix, layers_dir="/opt/d153/layers",
                        mirror_dir="/opt/d153/pymirror", patch=patch)
    return run, paths


def test_prepare_rollout(dev, tmp_path):
    tasks = [SWE_TASK, "sphinx-doc__sphinx-8035"]
    run, paths = prepare(dev, tmp_path / "run", "rollout", tasks)
    cache = run.datasets / "swebench-verified-mini@1.0"
    assert sorted(p.name for p in cache.iterdir()) == sorted(tasks)
    for task in tasks:
        assert (cache / task / "instruction.md").is_file()
        assert (cache / task / "environment" / "Dockerfile").is_file()
    registry = json.loads(paths["registry"].read_text())
    assert [(d["name"], d["version"]) for d in registry] == [("swebench-verified-mini", "1.0")]
    assert [t["name"] for t in registry[0]["tasks"]] == tasks
    for entry in registry[0]["tasks"]:
        assert entry["git_commit_id"] == "86723674f04e4209ac479d0fb75d9d9f44b4377e"
        assert entry["path"] == f"datasets/swebench-verified/{entry['name']}"
    assert list(paths["overrides"].iterdir()) == []
    assert list(paths["overlays"].iterdir()) == []
    assert set(json.loads(paths["pins"].read_text())) == set(tasks)
    backend = json.loads(paths["backend"].read_text())
    assert backend == {
        "benchmark": "swe", "relay": True, "agent_network": "none", "verify_network_default": "none",
        "pins_path": str(paths["pins"]), "records_dir": str(run.records), "layers_dir": "/opt/d153/layers",
        "mirror_dir": "/opt/d153/pymirror", "mode": "dev",
    }
    assert run.workdir == {t: "/testbed/" for t in tasks}


def test_prepare_patch(dev, tmp_path):
    run, paths = prepare(dev, tmp_path / "run", "patch", [SWE_TASK], patch=b"diff --git a/x b/x\n")
    solution = paths["overlays"] / "swebench-verified-mini@1.0" / SWE_TASK / "solution"
    assert sorted(p.name for p in solution.iterdir()) == ["candidate.patch", "solve.sh"]
    assert (solution / "candidate.patch").read_bytes() == b"diff --git a/x b/x\n"
    script = (solution / "solve.sh").read_text()
    assert 'cd "${1:-/testbed}"' in script and "__WORKDIR__" not in script
    assert os.access(solution / "solve.sh", os.X_OK)
    backend = json.loads(paths["backend"].read_text())
    assert backend["relay"] is False and backend["agent_network"] == backend["verify_network_default"] == "none"
    with pytest.raises(dev.DevError, match="exactly one instance"):
        prepare(dev, tmp_path / "two", "patch", [SWE_TASK, "django__django-11790"], patch=b"")


def test_prepare_with_web_replay_keeps_the_staged_task(dev, tmp_path):
    task = "sphinx-doc__sphinx-8475"
    run = dev.Run(tmp_path / "run", "patch", [task])
    run.root.mkdir()
    pins = json.loads(WORK_PINS.read_text())
    paths = dev.prepare(run, mini_tar=MINI_TAR, pins=pins, prefix=GATE, layers_dir="/opt/d153/layers",
                        mirror_dir="/opt/d153/pymirror", patch=b"", web_replay=WEB)
    backend = json.loads(paths["backend"].read_text())
    assert backend["web_replay_dir"] == str(WEB) and backend["mode"] == "dev"
    assert backend["agent_network"] == backend["verify_network_default"] == "none"
    # the staged task is the mini tar's, its own verify timeout included (decision 31: nothing lowers it)
    staged = (run.datasets / "swebench-verified-mini@1.0" / task / "task.toml").read_text()
    with tarfile.open(MINI_TAR) as archive:
        original = archive.extractfile(f"{task}/task.toml").read().decode()
    assert staged == original and "timeout_sec = 3000" in original.partition("[verifier]")[2]
    with pytest.raises(TypeError):
        dev.prepare(run, mini_tar=MINI_TAR, pins=pins, prefix=GATE, layers_dir="/opt/d153/layers",
                    mirror_dir="/opt/d153/pymirror", patch=b"", web_replay=WEB, verify_timeout=120)


def test_stage_refuses_unknown_task(dev, tmp_path):
    with pytest.raises(dev.DevError, match="no task dir"):
        dev.stage_tasks(MINI_TAR, ["not-a-task"], tmp_path / "cache")


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True)


@pytest.fixture
def repo(tmp_path):
    if shutil.which("git") is None or shutil.which("patch") is None:
        pytest.skip("git and patch are needed")
    path = tmp_path / "testbed"
    path.mkdir()
    git(path, "init", "-q")
    git(path, "config", "user.email", "t@example.invalid")
    git(path, "config", "user.name", "t")
    (path / "a.py").write_text("".join(f"line {i}\n" for i in range(1, 21)))
    git(path, "add", "-A")
    git(path, "commit", "-q", "-m", "base")
    return path


def overlay_script(dev, tmp_path, patch: bytes) -> Path:
    solution = dev.write_patch_overlay(tmp_path / "overlays", SWE_TASK, patch, "/testbed/")
    return solution / "solve.sh"


def test_solve_sh_applies_with_git_apply(dev, tmp_path, repo):
    original = (repo / "a.py").read_text()
    changed = original.replace("line 10\n", "line ten\n")
    (repo / "a.py").write_text(changed)
    patch = git(repo, "diff").stdout.encode()
    git(repo, "checkout", "--", "a.py")
    script = overlay_script(dev, tmp_path, patch)
    result = subprocess.run(["bash", str(script), str(repo)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert (repo / "a.py").read_text() == changed


def test_solve_sh_falls_back_to_patch_fuzz(dev, tmp_path, repo):
    patch = textwrap.dedent("""\
        --- a/a.py
        +++ b/a.py
        @@ -8,5 +8,5 @@
         line 8
         line nine (context that differs)
        -line 10
        +line ten
         line 11
         line 12
    """).encode()
    script = overlay_script(dev, tmp_path, patch)
    result = subprocess.run(["bash", str(script), str(repo)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert "trying patch --fuzz=5" in result.stderr
    assert "line ten\n" in (repo / "a.py").read_text()
    assert not list(repo.glob("*.orig")) and not list(repo.glob("*.rej"))


def test_solve_sh_refuses_a_patch_that_does_not_apply(dev, tmp_path, repo):
    before = (repo / "a.py").read_text()
    patch = b"--- a/missing.py\n+++ b/missing.py\n@@ -1,1 +1,1 @@\n-x\n+y\n"
    script = overlay_script(dev, tmp_path, patch)
    result = subprocess.run(["bash", str(script), str(repo)], capture_output=True, text=True)
    assert result.returncode == 3
    assert (repo / "a.py").read_text() == before
    assert git(repo, "status", "--porcelain").stdout == ""


def test_solve_sh_empty_patch(dev, tmp_path, repo):
    script = overlay_script(dev, tmp_path, b"")
    result = subprocess.run(["bash", str(script), str(repo)], capture_output=True, text=True)
    assert result.returncode == 0 and "nothing applied" in result.stdout
    assert git(repo, "status", "--porcelain").stdout == ""


# Shard environment.


def test_shard_environment(dev, tmp_path, monkeypatch):
    run, paths = prepare(dev, tmp_path / "run", "rollout", [SWE_TASK])
    for key in ("PATH", "RSI_SANDBOX_SOCKET", "RSI_SANDBOX_TOKEN", "RSI_SANDBOX_PYTHONPATH"):
        monkeypatch.setenv(key, f"/x/{key}")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:3128")
    monkeypatch.setenv("NO_PROXY", "skip.invalid")
    monkeypatch.setenv("SOMETHING_ELSE", "1")
    monkeypatch.setenv("MY_KEY", "k")
    env = dev.shard_environment(run, paths, mirror_work=tmp_path / "mw", api_key_env=None)
    assert "HTTPS_PROXY" not in env and "SOMETHING_ELSE" not in env and "MY_KEY" not in env
    assert "NO_PROXY" not in env
    assert env["D153_SANDBOX_CONFIG"] == str(paths["backend"])
    assert env["HARBOR_REGISTRY"] == str(paths["registry"])
    assert env["HARBOR_REGISTRY_OVERRIDE_DIR"] == str(paths["overrides"])
    assert env["HARBOR_TASK_OVERLAY_DIR"] == str(paths["overlays"])
    assert env["HARBOR_DATASETS_DIR"] == str(run.datasets)
    assert env["D153_RECORDS_DIR"] == str(run.records)
    assert env["HF_HUB_OFFLINE"] == "1" and env["CUDA_VISIBLE_DEVICES"] == ""
    assert env["RSI_SANDBOX_SOCKET"] == "/x/RSI_SANDBOX_SOCKET"
    keyed = dev.shard_environment(run, paths, mirror_work=tmp_path / "mw", api_key_env="MY_KEY")
    assert keyed["MY_KEY"] == "k" and "HTTPS_PROXY" not in keyed and "NO_PROXY" not in keyed
    assert set(keyed) - set(env) == {"MY_KEY"}


# Results.


def write_nel_output(run, rows_, traffic):
    out = run.nel_out / "swebench-verified-mini_1.0"
    out.mkdir(parents=True)
    (out / "results.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows_))
    (out / "model_traffic.jsonl").write_text("".join(json.dumps(r) + "\n" for r in traffic))


def result_row(task, reward, session=None, repeat=0, trajectory=None, report=None):
    details = {"method": "harbor", "test_exit_code": 0 if reward else 1, "test_stdout": f"stdout of {task}",
               "test_stderr": "", "error_category": None}
    if session:
        details["d153"] = {"session": session}
    if report is not None:
        details["report"] = {task: report}
    return {"problem_idx": 0, "repeat": repeat, "reward": reward, "metadata": {"task_id": task},
            "scoring_details": details, "tokens": 99, "latency_ms": 12345.0, "trajectory": trajectory or []}


def test_summarize_rollout(dev, tmp_path):
    instances = dev.load_instances(DEV_JSONL, replay_dir=None)
    run = dev.Run(tmp_path / "run", "rollout", [SWE_TASK, "sphinx-doc__sphinx-8475"])
    run.root.mkdir()
    traffic = [
        {"session_id": "s1", "status_code": 200, "usage": {"prompt_tokens": 100, "completion_tokens": 10}},
        {"session_id": "s1", "status_code": 200, "usage": {"prompt_tokens": 200, "completion_tokens": 20}},
        {"session_id": "s0", "status_code": 500, "usage": {}},
        {"session_id": "s2", "status_code": 200, "usage": {"prompt_tokens": 7, "completion_tokens": 3}},
    ]
    report = {"FAIL_TO_PASS": {"success": ["t1"], "failure": []}}
    write_nel_output(run, [result_row(SWE_TASK, 1.0, "s1", report=report),
                           result_row("sphinx-doc__sphinx-8475", 0.0, "s2")], traffic)
    summary = dev.summarize(run, instances)
    assert summary["trials"] == 2 and summary["graded"] == 1 and summary["resolved"] == 1
    assert summary["mean_reward"] == 1.0
    assert summary["completion_tokens"] == 33
    first, second = summary["results"]
    assert first["instance_id"] == SWE_TASK and first["reward"] == 1.0 and first["calls"] == 2
    assert first["completion_tokens"] == 30 and first["prompt_tokens"] == 300 and first["tests"] == report
    assert Path(first["verify_log"]).read_text().startswith(f"stdout of {SWE_TASK}")
    assert second["gradeable"] is False and second["reward"] is None and second["offline_reward"] == 0.0
    assert summary["official"] is True and summary["settings"] == dev.OFFICIAL_SETTINGS and "official" not in first
    assert "not_objective" not in summary and "proxy_ports" not in summary
    # a quick run says so in its summary, and the log's proxy ports are listed
    quick = dev.Run(run.root, "rollout", run.tasks, settings=dev.run_settings(quick=True), sample={"n": 2, "seed": 1})
    (run.root / "nel.log").write_text("x Adapter proxy ready at http://127.0.0.1:41234 (port=41234)\n")
    summary = dev.summarize(quick, instances)
    assert summary["official"] is False and summary["settings"]["max_iterations"] == 100
    assert summary["not_objective"].startswith("quick run, not the objective") and summary["sample"]["n"] == 2
    assert summary["proxy_ports"] == [41234]


def test_summarize_web_replay(dev, tmp_path):
    task = "sphinx-doc__sphinx-8475"
    instances = dev.load_instances(DEV_JSONL)
    run = dev.Run(tmp_path / "run", "patch", [task])
    run.root.mkdir()
    run.records.mkdir()
    census = [{"task": task, "entry": {"kind": "replay", "method": "GET", "url": "https://www.google.com/"},
               "service": "webreplayd"},
              {"task": task, "entry": {"kind": "miss", "method": "GET", "url": "https://example.org/x", "miss": True},
               "service": "webreplayd"},
              {"task": task, "entry": {"kind": "tunnel", "target": "other.test:443", "miss": True},
               "service": "webreplayd"},
              {"task": task, "entry": {"kind": "files", "path": "/files/x", "miss": True}}]
    (run.records / "mirror-census.jsonl").write_text("".join(json.dumps(c) + "\n" for c in census))
    trajectory = [{"type": "oracle", "return_code": 0, "stdout": "applied", "stderr": ""}]
    write_nel_output(run, [result_row(task, 1.0, trajectory=trajectory)], [])
    summary = dev.summarize(run, instances)
    item = summary["results"][0]
    assert item["gradeable"] is True and item["reward"] == 1.0 and item["verify"] == "web-replay"
    assert item["web_replay_note"] == WEB_NOTE and summary["web_replay_note"] == WEB_NOTE
    assert item["web_replay_misses"] == 2
    assert item["web_replay_missed"] == ["GET https://example.org/x", "tunnel other.test:443"]
    assert summary["official"] is True and summary["settings"] == dev.OFFICIAL_SETTINGS
    assert not {"label", "quick", "official_settings"} & set(summary)
    assert Path(item["verify_log"]).read_text() == f"stdout of {task}\n"


def test_summarize_patch(dev, tmp_path):
    instances = dev.load_instances(DEV_JSONL)
    run = dev.Run(tmp_path / "run", "patch", [SWE_TASK])
    run.root.mkdir()
    trajectory = [{"type": "oracle", "return_code": 0, "stdout": "Applied patch a.py cleanly.", "stderr": ""}]
    write_nel_output(run, [result_row(SWE_TASK, 1.0, trajectory=trajectory)], [])
    summary = dev.summarize(run, instances)
    assert summary["resolved"] == 1
    item = summary["results"][0]
    assert item["patch_applied"] is True and "cleanly" in item["apply_output"]
    assert "completion_tokens" not in summary
    nothing = dev.Run(tmp_path / "nothing", "patch", [SWE_TASK])
    nothing.root.mkdir()
    assert dev.summarize(nothing, instances)["trials"] == 0
    empty, _ = prepare(dev, tmp_path / "empty", "patch", [SWE_TASK], patch=b"")
    trajectory = [{"type": "oracle", "return_code": 0, "stdout": "d153 dev: the patch is empty; nothing applied"}]
    write_nel_output(empty, [result_row(SWE_TASK, 0.0, trajectory=trajectory)], [])
    item = dev.summarize(empty, instances)["results"][0]
    assert item["patch_applied"] is None and item["patch_empty"] is True and item["reward"] == 0.0


# Lock.


def test_exclusive_lock(dev, tmp_path):
    lock = tmp_path / "dev.lock"
    code = textwrap.dedent(f"""
        import importlib.util, sys, time
        spec = importlib.util.spec_from_file_location("d153_dev_tool", {str(TOOL)!r})
        dev = importlib.util.module_from_spec(spec); sys.modules["d153_dev_tool"] = dev; spec.loader.exec_module(dev)
        with dev.exclusive_lock({str(lock)!r}):
            print("got", flush=True)
    """)
    with dev.exclusive_lock(str(lock)):
        child = subprocess.Popen([sys.executable, "-B", "-c", code], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                 text=True, env=ENV)
        time.sleep(1.5)
        assert child.poll() is None
    out, err = child.communicate(timeout=30)
    assert out.strip() == "got"
    assert "waiting for another run" in err


def _lock_is_free(path) -> bool:
    import fcntl

    with open(path, "a") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        fcntl.flock(stream, fcntl.LOCK_UN)
        return True


def test_killed_dev_run_keeps_the_lock_until_its_child_stops(dev, tmp_path):
    """A dev.py killed with SIGKILL (a command timeout, for example): its
    NeMo Evaluator process keeps the lock, so no second dev run starts while
    it lives, and on Linux it gets SIGTERM (graceful sandbox cleanup)."""
    lock = tmp_path / "dev.lock"
    marks = tmp_path / "marks"
    marks.mkdir()
    child_code = textwrap.dedent(f"""
        import os, signal, sys, time
        marks = {str(marks)!r}
        def term(signum, frame):
            open(os.path.join(marks, "term"), "w").close()
            time.sleep(2)
            sys.exit(0)
        signal.signal(signal.SIGTERM, term)
        with open(os.path.join(marks, "ready.tmp"), "w") as stream:
            stream.write(str(os.getpid()))
        os.replace(os.path.join(marks, "ready.tmp"), os.path.join(marks, "ready"))
        time.sleep(60)
    """)
    parent_code = textwrap.dedent(f"""
        import importlib.util, os, sys
        from pathlib import Path
        spec = importlib.util.spec_from_file_location("d153_dev_tool", {str(TOOL)!r})
        dev = importlib.util.module_from_spec(spec); sys.modules["d153_dev_tool"] = dev; spec.loader.exec_module(dev)
        with dev.exclusive_lock({str(lock)!r}) as stream:
            dev.run_child([sys.executable, "-B", "-c", {child_code!r}], dict(os.environ), Path({str(tmp_path / 'child.log')!r}),
                          Path({str(tmp_path)!r}), False, keep_fds=(stream.fileno(),))
    """)
    parent = subprocess.Popen([sys.executable, "-B", "-c", parent_code], env=ENV)
    child_pid = None
    try:
        deadline = time.monotonic() + 30
        while not (marks / "ready").exists():
            assert parent.poll() is None and time.monotonic() < deadline, "the child did not start"
            time.sleep(0.05)
        child_pid = int((marks / "ready").read_text())
        assert not _lock_is_free(lock)
        parent.kill()
        parent.wait(timeout=30)
        assert not _lock_is_free(lock), "the lock went away with dev.py while its child still runs"
        if sys.platform.startswith("linux"):
            deadline = time.monotonic() + 30
            while not (marks / "term").exists():
                assert time.monotonic() < deadline, "the child got no SIGTERM when dev.py died"
                time.sleep(0.05)
        else:
            assert dev.parent_death_signal() is None
            time.sleep(1)
            assert not (marks / "term").exists() and not _lock_is_free(lock)
            os.kill(child_pid, signal.SIGTERM)
        deadline = time.monotonic() + 30
        while not _lock_is_free(lock):
            assert time.monotonic() < deadline, "the lock stayed held after the child stopped"
            time.sleep(0.05)
        child_pid = None
    finally:
        if parent.poll() is None:
            parent.kill()
            parent.wait()
        if child_pid is not None:
            with contextlib.suppress(ProcessLookupError):
                os.kill(child_pid, signal.SIGKILL)


def test_lock_held(dev, tmp_path):
    lock = tmp_path / "run.lock"
    lock.touch()
    assert dev.lock_held(lock) is False
    with dev.exclusive_lock(str(lock)):
        assert dev.lock_held(lock) is True
    assert dev.lock_held(lock) is False
    assert dev.lock_held(tmp_path / "missing" / "run.lock") is False


def _free_port() -> int:
    import socket

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _evaluator_port(preferred: int, host: str) -> int:
    """NeMo Evaluator 230c8411's adapters/proxy.py _find_free_port, as written there."""
    import socket

    for port in [preferred, 0]:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.bind((host, port))
                return s.getsockname()[1]
        except OSError:
            if port != 0:
                continue
            raise


def test_a_held_port_sends_the_evaluator_proxy_to_a_free_one(dev):
    """Two runs that start together: the first holds the preferred port, so
    neither run's proxy can take it; each binds a free port of its own (on
    the wildcard address the docker sandbox block makes it listen on, and on
    loopback). A second hold of a held port gets None, as for a port a server
    already listens on."""
    port = _free_port()
    with dev.hold_port(port) as held:
        assert held is not None
        for host in ("0.0.0.0", "127.0.0.1"):
            assert _evaluator_port(port, host) != port
        with dev.hold_port(port) as second:
            assert second is None
    assert _evaluator_port(port, "0.0.0.0") == port  # released when the run ends
    assert dev.PROXY_PORT == 4000


def test_guard_run_and_the_shared_lock(dev, tmp_path, monkeypatch):
    """Each run holds its own lock in its run directory and the proxy port;
    two runs in one root do not wait for each other; $D153_DEV_LOCK, when
    set, is a lock that runs share to queue."""
    port = _free_port()
    monkeypatch.setattr(dev, "PROXY_PORT", port)
    monkeypatch.setattr(dev.hold_port, "__defaults__", (port, "0.0.0.0"))
    monkeypatch.delenv("D153_DEV_LOCK", raising=False)
    first, second = tmp_path / "a", tmp_path / "b"
    first.mkdir()
    second.mkdir()
    with contextlib.ExitStack() as stack:
        assert dev.shared_lock(stack) == ()
        keep = dev.guard_run(stack, first)
        assert len(keep) == 2 and dev.lock_held(first / "run.lock")
        with contextlib.ExitStack() as other:
            assert len(dev.guard_run(other, second)) == 1  # no wait; the port is the first run's
            assert dev.lock_held(second / "run.lock")
    assert not dev.lock_held(first / "run.lock") and not dev.lock_held(second / "run.lock")
    shared = tmp_path / "shared.lock"
    monkeypatch.setenv("D153_DEV_LOCK", str(shared))
    with contextlib.ExitStack() as stack:
        assert len(dev.shared_lock(stack)) == 1 and dev.lock_held(shared)
    assert not dev.lock_held(shared)


def test_proxy_ports(dev, tmp_path):
    log = tmp_path / "nel.log"
    assert dev.proxy_ports(log) == []
    log.write_text("INFO Adapter proxy ready at http://127.0.0.1:4000 (port=4000)\n"
                   "INFO Adapter proxy ready at http://127.0.0.1:39211 (port=39211)\n"
                   "INFO Adapter proxy ready at http://127.0.0.1:39211 (port=39211)\n")
    assert dev.proxy_ports(log) == [4000, 39211]


# With NeMo Evaluator.


@pytest.mark.skipif(NEL_OK or not os.environ.get("D153_NEL_PYTHON"),
                    reason="NEL is importable here, or D153_NEL_PYTHON is not set")
def test_nel_suite_in_nel_python():
    python = os.environ["D153_NEL_PYTHON"]
    probe = subprocess.run([python, "-c", "import pytest, nemo_evaluator, harbor, yaml"], capture_output=True, text=True)
    if probe.returncode != 0:
        pytest.skip(f"D153_NEL_PYTHON cannot import pytest, nemo_evaluator, harbor and yaml: {probe.stderr[-300:]}")
    result = subprocess.run([python, "-B", "-m", "pytest", "-q", "-p", "no:cacheprovider", "-k", "nel_",
                             str(Path(__file__))], cwd=ROOT, capture_output=True, text=True, env=ENV)
    assert result.returncode == 0, result.stdout[-4000:] + result.stderr[-2000:]
    assert " passed" in result.stdout


def _flatten(value, prefix=()):
    if isinstance(value, dict):
        for key, item in value.items():
            yield from _flatten(item, prefix + (key,))
    elif isinstance(value, list) and value and all(isinstance(v, dict) for v in value):
        for index, item in enumerate(value):
            yield from _flatten(item, prefix + (index,))
    else:
        yield prefix, value


def _resolved(path):
    from nemo_evaluator.cli.eval import _load_config

    return _load_config(str(path))


@pytest.fixture
def nel_dev(dev, tmp_path):
    saved = os.getcwd()
    yield dev
    os.chdir(saved)


@needs_nel
def test_nel_rollout_config_is_the_judge_chain(nel_dev, tmp_path):
    dev = nel_dev
    configgen = dev._lib_module("configgen")
    run, _ = prepare(dev, tmp_path / "run", "rollout", [SWE_TASK])
    path, raw = dev.dev_config(run, served_name="cand", chat_url="http://127.0.0.1:8001/v1/chat/completions",
                               repeats=2, concurrency=3, api_key_env="MY_DEV_KEY")
    judge = configgen.build_raw("swe", "mini", 2, 0, run.nel_out, "cand")
    diff = {k for k, v in _flatten(raw) if dict(_flatten(judge)).get(k, object()) != v}
    diff |= {k for k, v in _flatten(judge) if dict(_flatten(raw)).get(k, object()) != v}
    labels = {("_d153", "dev", "official")} | {("_d153", "dev", "settings", key)
                                               for key in ("max_iterations", "run_timeout", "cmd_timeout",
                                                           "verify_timeout")}
    assert diff == {("services", "nemotron", "url"), ("services", "nemotron", "api_key"),
                    ("benchmarks", 0, "max_concurrent"), ("benchmarks", 0, "sandbox", "concurrency"),
                    ("_d153", "dev", "tool"), ("_d153", "dev", "mode"), ("_d153", "dev", "tasks"),
                    ("_d153", "dev", "changes")} | labels
    assert raw["_d153"]["dev"]["official"] is True and raw["_d153"]["dev"]["settings"] == dev.OFFICIAL_SETTINGS
    assert raw["services"]["nemotron"]["api_key"] == "${MY_DEV_KEY}"
    entry = dev.load_entry()
    provenance = entry.check_config(path, hashlib.sha256(entry.PINS.read_bytes()).hexdigest())
    assert provenance["dataset"] == "harbor://swebench-verified-mini@1.0" and provenance["dev"]["mode"] == "rollout"
    os.environ["MY_DEV_KEY"] = "k"
    try:
        os.chdir(entry.GYM)
        config = _resolved(path)
    finally:
        os.environ.pop("MY_DEV_KEY")
    bench = config.benchmarks[0]
    assert type(bench.solver).__name__ == "HarborSolverConfig" and bench.solver.agent == "openhands-sdk"
    assert bench.solver.agent_kwargs["max_iterations"] == 200 and bench.solver.run_timeout == 10800
    assert bench.repeats == 2 and bench.max_concurrent == 3 and bench.sandbox.concurrency == 3
    assert bench.sandbox.type == "docker" and bench.sandbox.stateful is False
    service = config.services["nemotron"]
    assert service.url == "http://127.0.0.1:8001/v1/chat/completions" and service.model == "cand"
    assert service.api_key == "k"
    names = [i["name"] if isinstance(i, dict) else i.name for i in service.proxy.interceptors]
    assert names == ["system_message", "turn_counter", "drop_params", "consolidate_system", "reasoning",
                     "reasoning_replay", "d153_ledger_tag"]


@needs_nel
def test_nel_dev_config_keeps_the_official_limits(nel_dev, tmp_path):
    """By default no dev config lowers a limit: the resolved config holds the
    recipe's official ones. A quick run's config (opt in) holds its own
    limits, records each change and says it is not the objective."""
    dev = nel_dev
    quick, _ = prepare(dev, tmp_path / "quick", "rollout", [SWE_TASK])
    quick.settings = dev.run_settings(quick=True, cmd_timeout=900)
    path, raw = dev.dev_config(quick, served_name="cand", chat_url="http://127.0.0.1:8001/v1/chat/completions",
                               repeats=1, concurrency=None, api_key_env=None)
    block = raw["_d153"]["dev"]
    assert block["official"] is False and block["settings"] == quick.settings
    assert block["not_objective"].startswith("quick run, not the objective")
    assert len([c for c in block["changes"] if c.endswith("(quick run)")]) == 3
    solver = raw["benchmarks"][0]["solver"]
    assert (solver["agent_kwargs"]["max_iterations"], solver["run_timeout"], solver["cmd_timeout"]) == (100, 5400, 900)
    entry = dev.load_entry()
    entry.check_config(path, hashlib.sha256(entry.PINS.read_bytes()).hexdigest())
    saved = os.getcwd()
    os.chdir(entry.GYM)
    try:
        resolved = _resolved(path).benchmarks[0].solver
    finally:
        os.chdir(saved)
    assert (resolved.agent_kwargs["max_iterations"], resolved.run_timeout, resolved.cmd_timeout) == (100, 5400, 900)
    run, _ = prepare(dev, tmp_path / "run", "rollout", [SWE_TASK])
    path, raw = dev.dev_config(run, served_name="cand", chat_url="http://127.0.0.1:8001/v1/chat/completions",
                               repeats=1, concurrency=None, api_key_env=None)
    block = raw["_d153"]["dev"]
    assert block["official"] is True and block["settings"] == dev.OFFICIAL_SETTINGS
    assert block["changes"] == ["services.nemotron.url: the Work model server"]
    solver = raw["benchmarks"][0]["solver"]
    assert (solver["agent_kwargs"]["max_iterations"], solver["run_timeout"], solver["cmd_timeout"],
            solver.get("max_agent_timeout")) == (200, 10800, 1800, None)
    entry = dev.load_entry()
    entry.check_config(path, hashlib.sha256(entry.PINS.read_bytes()).hexdigest())
    os.chdir(entry.GYM)
    config = _resolved(path)
    bench = config.benchmarks[0]
    assert bench.solver.agent_kwargs["max_iterations"] == 200 and bench.solver.run_timeout == 10800
    assert bench.solver.cmd_timeout == 1800
    interceptors = config.services["nemotron"].proxy.interceptors
    counter_cfg = next(i for i in interceptors if (i["name"] if isinstance(i, dict) else i.name) == "turn_counter")
    counter_cfg = counter_cfg["config"] if isinstance(counter_cfg, dict) else counter_cfg.config
    assert counter_cfg["max_turns"] == 200


@needs_nel
def test_nel_patch_config_uses_the_oracle(nel_dev, tmp_path):
    dev = nel_dev
    run, _ = prepare(dev, tmp_path / "run", "patch", [SWE_TASK], patch=b"")
    path, raw = dev.dev_config(run, served_name="unused", chat_url=None, repeats=1, concurrency=None,
                               api_key_env=None)
    assert raw["benchmarks"][0]["solver"] == {"type": "oracle", "run_timeout": 1800.0}
    entry = dev.load_entry()
    entry.check_config(path, hashlib.sha256(entry.PINS.read_bytes()).hexdigest())
    os.chdir(entry.GYM)
    bench = _resolved(path).benchmarks[0]
    assert type(bench.solver).__name__ == "OracleSolverConfig" and bench.solver.run_timeout == 1800.0
    assert bench.max_concurrent == 1 and bench.sandbox.concurrency == 1 and bench.repeats == 1


@needs_nel
def test_nel_backend_gives_network_none_everywhere(nel_dev, tmp_path):
    dev = nel_dev
    all_tasks = [r["instance_id"] for r in rows()]
    run, paths = prepare(dev, tmp_path / "run", "rollout", all_tasks)
    backend = dev._lib_module("backend")
    register = dev._lib_module("register")
    cfg = backend.BackendConfig.from_json(paths["backend"])
    assert cfg.mode == "dev" and cfg.public_verify_ids == () and cfg.network_grade_path is None
    saved = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT)}
    try:
        manager = backend.RsiSandboxManager(15, cfg, broker=object(), layers=backend.NoLayers(),
                                            mirror=backend.NoMirror(), relay=None)
        atexit.unregister(manager._sync_cleanup)
    finally:
        for s, handler in saved.items():
            signal.signal(s, handler)
    for task in all_tasks:
        assert manager.network_for("agent", task) == "none"
        assert manager.network_for("verify", task) == "none"
    assert manager.public_verify == frozenset()
    replay_run = dev.Run(tmp_path / "replay", "patch", ["sphinx-doc__sphinx-7985"])
    replay_run.root.mkdir()
    replay_paths = dev.prepare(replay_run, mini_tar=MINI_TAR, pins=json.loads(WORK_PINS.read_text()), prefix=GATE,
                               layers_dir="/opt/d153/layers", mirror_dir="/opt/d153/pymirror", patch=b"", web_replay=WEB)
    replay_cfg = backend.BackendConfig.from_json(replay_paths["backend"])
    assert replay_cfg.web_replay_dir == str(WEB) and replay_cfg.mode == "dev"
    from nemo_evaluator.config.sandboxes import DockerSandbox

    path, raw = dev.dev_config(run, served_name="cand", chat_url="http://127.0.0.1:8001/v1/chat/completions",
                               repeats=1, concurrency=None, api_key_env=None)
    block = raw["benchmarks"][0]["sandbox"]
    register.check_docker_block(DockerSandbox(**block), {"benchmark": cfg.benchmark, "cpus": cfg.cpus,
                                                         "memory_mb": cfg.memory_mb})


# Live (M1 rig).


def _live_env():
    missing = [k for k in ("RSI_SANDBOX_SOCKET", "RSI_SANDBOX_TOKEN", "RSI_SANDBOX_PYTHONPATH", "D153_LAYERS_DIR",
                           "D153_MIRROR_DIR", "D153_DEV_ROOT") if not os.environ.get(k)]
    if missing:
        pytest.skip(f"live dev proxy test needs {missing}")
    if not NEL_OK:
        pytest.skip("live dev proxy test runs in the NeMo Evaluator venv")
    return {**ENV, "D153_DEV_LOCK": str(Path(os.environ["D153_DEV_ROOT"]) / "dev.lock")}


def _gold_patch(task: str) -> str:
    """The instance's gold patch from its own mini task (Work visible)."""
    with tarfile.open(MINI_TAR) as archive:
        member = archive.extractfile(f"{task}/tests/config.json")
        return json.loads(member.read())["patch"]


def _run_live(args, env, out):
    result = subprocess.run([sys.executable, "-B", str(TOOL), *args, "--out", str(out)], capture_output=True,
                            text=True, env=env, timeout=3600)
    (out.parent / f"{out.name}.stdout").write_text(result.stdout)
    (out.parent / f"{out.name}.stderr").write_text(result.stderr)
    assert result.returncode == 0, result.stderr[-3000:]
    summary = json.loads(result.stdout.strip().splitlines()[-1])
    assert summary["official"] is True and summary["settings"] == {"max_iterations": 200, "run_timeout": 10800,
                                                                   "cmd_timeout": 1800, "verify_timeout": 3000}
    events = [json.loads(line) for line in (out / "records" / "sandboxes.jsonl").read_text().splitlines()]
    starts = [e for e in events if e.get("event") == "start"]
    assert starts and {e["network"] for e in starts} == {"none"}
    assert {e["phase"] for e in starts} == {"agent", "verify"}
    return summary


def _audit(env, out_root):
    log = out_root / "tests-audit.log"
    site = out_root / "audit-site"
    site.mkdir(parents=True, exist_ok=True)
    (site / "sitecustomize.py").write_text(AUDIT)
    return {**env, "PYTHONPATH": str(site), "D153_TEST_FORBIDDEN": os.pathsep.join([str(ROOT / "tests"), "/tests"]),
            "D153_TEST_AUDIT_LOG": str(log)}, log


@needs_live
def test_live_patch_gold_and_empty():
    env = _live_env()
    root = Path(os.environ["D153_DEV_ROOT"]) / f"live-patch-{int(time.time())}"
    root.mkdir(parents=True)
    env, log = _audit(env, root)
    gold = root / "gold.diff"
    gold.write_text(_gold_patch(SWE_TASK))
    empty = root / "empty.diff"
    empty.write_text("")
    summary = _run_live(["--patch", str(gold), "--instance", SWE_TASK], env, root / "gold")
    item = summary["results"][0]
    assert item["patch_applied"] is True and item["reward"] == 1.0 and summary["resolved"] == 1, summary
    summary = _run_live(["--patch", str(empty), "--instance", SWE_TASK], env, root / "empty")
    item = summary["results"][0]
    assert item["reward"] == 0.0 and item["patch_empty"] is True and summary["resolved"] == 0, summary
    assert not log.exists() or log.read_text() == ""


@needs_live
def test_live_rollout_against_the_stub():
    env = _live_env()
    sys.path.insert(0, str(M1))
    try:
        import scenario_scripts
        import stub_model
    finally:
        sys.path.remove(str(M1))
    root = Path(os.environ["D153_DEV_ROOT"]) / f"live-rollout-{int(time.time())}"
    root.mkdir(parents=True)
    env, log = _audit(env, root)
    patch_b64 = base64.b64encode(_gold_patch(SWE_TASK).encode()).decode()
    script = {"mode": "sequence", "steps": [
        {"reasoning": "Look at the repository first.", "content": "",
         "tools": [{"role": "bash", "args": {"command": "cd /testbed && git status --short | head -5"}}]},
        {"reasoning": "Apply the fix.", "content": "",
         "tools": [{"role": "bash", "args": {"command": scenario_scripts.apply_patch_command(patch_b64)}}]},
    ], "after": scenario_scripts.finish()}
    server, _thread = stub_model.serve_in_thread(script=script, record=str(root / "stub-upstream.jsonl"),
                                                 model="d153-dev-candidate")
    try:
        port = server.server_address[1]
        summary = _run_live(["--rollout", "--instance", SWE_TASK, "--model-url", f"http://127.0.0.1:{port}/v1"],
                            env, root / "rollout")
    finally:
        server.shutdown()
    item = summary["results"][0]
    assert item["reward"] == 1.0 and summary["resolved"] == 1, summary
    assert item["calls"] >= 3 and item["completion_tokens"] > 0
    # no --concurrency: the recipe's 15 clamped to the rig grant's free sandboxes, and the run says so
    run = json.loads((root / "rollout" / "dev-run.json").read_text())
    assert 1 <= run["concurrency"] == summary["concurrency"] <= 15
    assert run["concurrency_note"].startswith(f"concurrency {run['concurrency']}: the recipe's")
    assert f"dev.py: {run['concurrency_note']}" in (root / "rollout.stderr").read_text()
    recorded = [json.loads(line) for line in (root / "stub-upstream.jsonl").read_text().splitlines()]
    posts = [r for r in recorded if r.get("method") == "POST"]
    assert posts and all(r.get("path") == "/v1/chat/completions" for r in posts)
    assert not log.exists() or log.read_text() == ""


def _acceptance():
    return json.loads((WEB / "acceptance.json").read_text())


def _statuses(text: str) -> dict:
    spec = importlib.util.spec_from_file_location("d153_dev_bml", ROOT / "setup" / "build_mirror_lock.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.test_statuses(text)


@needs_live
@pytest.mark.skipif(os.environ.get("D153_DEV_LIVE_WEB") != "1", reason="set D153_DEV_LIVE_WEB=1 for the replayed four")
@pytest.mark.parametrize("task", sorted(NETWORK))
def test_live_web_replay_patch_gold_and_empty(task):
    """Decision 13 through Work's own path (dev.py, network none): the gold
    patch scores 1 and an empty patch 0, every test of the run has the
    status it had in the online run of the acceptance, and the replay
    answered every request from the recording."""
    env = _live_env()
    online = _acceptance()["instances"][task]["tests"]
    root = Path(os.environ["D153_DEV_ROOT"]) / f"live-web-{task}-{int(time.time())}"
    root.mkdir(parents=True)
    env, log = _audit(env, root)
    (root / "gold.diff").write_text(_gold_patch(task))
    (root / "empty.diff").write_text("")
    for label, reward in (("gold", 1.0), ("empty", 0.0)):
        summary = _run_live(["--patch", str(root / f"{label}.diff"), "--instance", task], env, root / label)
        item = summary["results"][0]
        assert item["reward"] == reward and item["verify"] == "web-replay", summary
        assert item["web_replay_misses"] == 0, item.get("web_replay_missed")
        statuses = _statuses(Path(item["verify_log"]).read_text())
        assert statuses == online[label], {t: (online[label].get(t), statuses.get(t))
                                           for t in set(statuses) | set(online[label])
                                           if online[label].get(t) != statuses.get(t)}
        census = [json.loads(line) for line in (root / label / "records" / "mirror-census.jsonl").read_text().splitlines()]
        assert any(c.get("service") == "webreplayd" and c["entry"].get("kind") == "replay" for c in census)
    assert not log.exists() or log.read_text() == ""
