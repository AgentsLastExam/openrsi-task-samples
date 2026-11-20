#!/usr/bin/env python3
"""NeMo Evaluator 230c8411 on the M1 rig (runs in the rig's NEL venv).

Subcommands (each writes below ``--out``):

``verify``
    Gold and empty patch of the rig's SWE-bench Verified instance, each in a
    fresh verify sandbox: NEL's own ``HarborEnvironment`` seed (apply
    command, verify spec, metadata) and ``HarborEnvironment.verify`` (the
    task's official ``tests/test.sh``) on the rig sandbox with the L_task
    stand in. First with network ``public`` (the reference's condition;
    the gold sandbox also records the verifier's GitHub raw fetches through
    swebench's own code), then with network ``none``, the loopback mirror
    and the GitHub raw replay. Expected rewards in both: gold 1, empty 0.

``record-tb``
    One Terminus 2 trial of the rig's TB2.1 task through NEL's own CLI path
    (``_load_config`` of the Gym recipe plus overrides, ``LocalExecutor``):
    the real adapter proxy with the recipe chain in this process, the stub
    model behind it, a byte recording relay in front of it on the proxy's
    preferred port, the stateful lifecycle and verify on an E2B env with
    network ``public``. Records the client side and upstream request
    sequences and the capture bytes per episode.

``record-oh``
    One OpenHands SDK 1.17.0 trial of the SWE-V instance through the same
    NEL path. OpenHands runs inside the agent sandbox, so the recording
    stack runs there too, on loopback: the stub model, the same adapter
    proxy code started with the exact arguments NEL's orchestrator built in
    this process (only the upstream URL, the port and the traffic store
    differ), and the recording relay on the port NEL resolves the session
    URL to. The agent sandbox has network ``public`` for the reference's own
    install steps (shim, ``pip install openhands-sdk``); pip resolutions are
    pinned to the cutoff with ``PIP_CONSTRAINT`` (recording only). The
    stateless verify then runs offline with the mirror stand in.

PLUG POINTS (the full production path is ``trial.py``; these drivers keep
the recording and stand in steps):

* ``D153_M1_BACKEND``: the sandbox manager class, default the rig's
  ``rig_nel_sandbox:RigSandboxManager`` (constructed as ``cls(concurrency,
  RigConfig, shape)``). Naming the d153 backend
  (``d153nel.backend:RsiSandboxManager``) constructs it as interface I1
  defines it, ``RsiSandboxManager(concurrency, cfg: BackendConfig)``, with a
  ``BackendConfig`` built from the rig's values (``verify``: modes
  ``gate-swe-online`` for the online phase and ``gate-swe`` with the WP5
  mirror for the offline phase; ``record-tb``: benchmark ``tb``, network
  ``public``).
* ``D153_M1_HOOKS``: ``module:function`` called before NEL runs, with the
  pins file as interface I5 defines it (``register.install(pins_path)``;
  ``D153_M1_HOOKS_PINS`` or ``nel-pins.json`` beside the module).
* ``record-oh`` keeps the rig's recording driver: its recording stack is
  installed online in a ``public`` agent sandbox, which the d153 backend
  refuses by design (a SWE-V agent sandbox is never public), so naming the
  d153 backend for ``record-oh`` stops with that reason. The recording
  hooks ``on_agent_ready`` and ``before_stop`` exist on the rig driver only.
"""

from __future__ import annotations

import argparse
import asyncio
import importlib
import io
import json
import logging
import os
import re
import shutil
import socket
import sys
import tarfile
import tempfile
import time
from pathlib import Path
from urllib.parse import urlparse

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from common import PINS, TASK_ROOT, load_site, log, require, sha256_file, stamp, write_json  # noqa: E402
import recorder as relay  # noqa: E402
import stub_model  # noqa: E402
import stub_scripts  # noqa: E402

REC = "/opt/d153rec"
IN_SANDBOX_PROXY_PORT = 4100
IN_SANDBOX_STUB_PORT = 4200
SWE_RECIPE = "nemotron_recipes/lightning-3.5/instruct/nemo-evaluator/swebench-verified.yaml"
TB_RECIPE = "nemotron_recipes/lightning-3.5/instruct/nemo-evaluator/terminal-bench-2.1.yaml"


# Plug points.
def _load(spec: str):
    module, _, name = spec.partition(":")
    return getattr(importlib.import_module(module), name)


RIG_BACKEND = "rig_nel_sandbox:RigSandboxManager"


def backend_spec() -> str:
    return os.environ.get("D153_M1_BACKEND") or RIG_BACKEND


def uses_d153_backend() -> bool:
    return backend_spec().partition(":")[0].endswith("d153nel.backend")


def d153_backend_config(out: Path, *, benchmark: str, mode: str) -> dict:
    """A ``BackendConfig`` document (I1) for the rig drivers."""
    from rigdata import rig_dirs

    assets = TASK_ROOT / "tests" / "assets"
    dirs = rig_dirs()
    records = out / "records"
    records.mkdir(parents=True, exist_ok=True)
    config = {"benchmark": benchmark, "relay": False, "pins_path": str(assets / "images.json"),
              "records_dir": str(records), "mode": mode}
    if benchmark == "tb":
        return {**config, "agent_network": "public", "verify_network_default": "public"}
    config.update(agent_network="none", verify_network_default="none", layers_dir=str(dirs["layers"]),
                  network_allowed_path=str(assets / "network-grade-allowed.json"),
                  network_grade_path=str(assets / "network-grade.json"))
    if mode != "gate-swe-online":
        config["mirror_dir"] = str(dirs["mirror"])
        os.environ.setdefault("D153_MIRROR_WORK", str(dirs["mirror_work"]))
    return config


def make_manager(concurrency: int, out: Path, *, benchmark: str, mode: str = "smoke", **rig_options):
    """The plug point: the rig driver as ``cls(concurrency, RigConfig,
    shape)``, the d153 backend as I1 ``RsiSandboxManager(concurrency,
    BackendConfig)``."""
    cls = _load(backend_spec())
    if not uses_d153_backend():
        return cls(concurrency, rig_config(out, **rig_options), PINS["shape"])
    backend = importlib.import_module(cls.__module__)
    cfg = backend.BackendConfig.from_dict(d153_backend_config(out, benchmark=benchmark, mode=mode))
    return cls(concurrency, cfg)


def install_hooks(out: Path) -> dict:
    """``D153_M1_HOOKS`` called as I5 defines it: ``install(pins_path)``."""
    spec = os.environ.get("D153_M1_HOOKS")
    if not spec:
        return {"hooks": None, "note": "WP1 hooks not installed (plug point D153_M1_HOOKS)"}
    install = _load(spec)
    module = importlib.import_module(spec.partition(":")[0])
    pins = os.environ.get("D153_M1_HOOKS_PINS") or str(Path(module.__file__).with_name("nel-pins.json"))
    # Hook H3 appends every attempt to $D153_RECORDS_DIR/attempts.jsonl and
    # refuses to run without it.
    records = Path(os.environ.setdefault("D153_RECORDS_DIR", str(out / "records")))
    records.mkdir(parents=True, exist_ok=True)
    report = install(pins) or {}
    return {"hooks": spec, "pins": pins, "installed": report.get("hooks"), "pins_sha256": report.get("pins_sha256")}


# Helpers.
def work_dir() -> Path:
    return Path(require(load_site(), "D153_M1_WORKDIR"))


def images() -> list[dict]:
    swe, tb = PINS["images"]["swe"], PINS["images"]["tb"]
    return [
        {"kind": "swe", "task": swe["instance"], "ref": swe["ref"], "tag": swe["tag"]},
        {"kind": "tb", "task": tb["task"], "ref": tb["ref"], "tag": tb["tag"]},
    ]


def prepare_harbor(out: Path, which: str) -> dict:
    """A local Harbor registry naming exactly the rig's task (WP9 owns the
    real one); NEL downloads the task at the pinned commit through its own
    loader and applies its own overlays."""
    data = PINS["datasets"][which]
    harbor = out / "harbor"
    (harbor / "no-overrides").mkdir(parents=True, exist_ok=True)
    registry = [{
        "name": data["name"], "version": data["version"],
        "description": "M1 rig: one task",
        "tasks": [{"name": data["task"], "git_url": data["git_url"],
                   "git_commit_id": data["commit"], "path": data["path"]}],
    }]
    write_json(harbor / "registry.json", registry)
    datasets = work_dir() / "cache" / f"harbor-datasets-{which}"
    datasets.mkdir(parents=True, exist_ok=True)
    os.environ["HARBOR_REGISTRY"] = str(harbor / "registry.json")
    os.environ["HARBOR_REGISTRY_OVERRIDE_DIR"] = str(harbor / "no-overrides")
    os.environ["HARBOR_DATASETS_DIR"] = str(datasets)
    return {"registry": str(harbor / "registry.json"), "datasets_dir": str(datasets)}


def rig_config(out: Path, **options):
    from rig_nel_sandbox import RigConfig

    work = work_dir()
    mirror = work / "dl" / "verify-mirror"
    return RigConfig(
        images=images(),
        l_task_dir=str(work / "dl" / "l_task"),
        mirror_dir=str(mirror) if (mirror / "simple").is_dir() else None,
        records_dir=str(out / "sandbox"),
        **options,
    )


def free_port(preferred: int) -> int:
    for port in (preferred, 0):
        try:
            with socket.socket() as probe:
                probe.bind(("127.0.0.1", port))
                return probe.getsockname()[1]
        except OSError:
            continue
    raise RuntimeError("no free port")


class ProxyCapture:
    """Wrap ``start_adapter_proxy``: keep the exact arguments NEL's
    orchestrator built and point the job side relay at the proxy."""

    def __init__(self, relay_server=None):
        self.kwargs: dict | None = None
        self.port: int | None = None
        self.relay = relay_server

    def install(self):
        import nemo_evaluator.adapters.proxy as proxy

        original = proxy.start_adapter_proxy

        def wrapped(**kwargs):
            self.kwargs = json.loads(json.dumps(kwargs, default=str))
            handle = original(**kwargs)
            self.port = handle.port
            if self.relay is not None:
                self.relay.set_upstream("127.0.0.1", handle.port)
            log(f"adapter proxy started on {handle.port} (preferred {kwargs.get('port', 4000)})")
            return handle

        proxy.start_adapter_proxy = wrapped


def run_nel_cli(recipe: str, overrides: list[str], out: Path) -> dict:
    """``nel eval run RECIPE -O ...`` minus click: the CLI's own steps."""
    from nemo_evaluator.cli.eval import _load_config, _patch_litellm_timestamps
    from nemo_evaluator.executors.local_executor import LocalExecutor

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    gym = work_dir() / "src" / "gym"
    os.chdir(gym)  # the recipe's instruction_template is Gym root relative
    _patch_litellm_timestamps()
    config = _load_config(recipe, overrides=tuple(overrides))
    status = {"recipe": recipe, "recipe_sha256": sha256_file(gym / recipe), "overrides": overrides}
    started = time.monotonic()
    try:
        LocalExecutor().run(config)
        status["exit"] = 0
    except SystemExit as exit_:
        status["exit"] = exit_.code
    status["seconds"] = round(time.monotonic() - started, 1)
    return status


def patch_manager_factory(factory):
    import nemo_evaluator.orchestration.orchestrator as orchestrator

    orchestrator._make_sandbox_manager = factory


def rig_files_sha256() -> dict:
    """The rig code that produced a recording, hashed when it ran."""
    names = ("stub_model.py", "stub_scripts.py", "recorder.py", "proxy_boot.py", "nel_run.py", "rig_nel_sandbox.py")
    return {name: sha256_file(HERE / name) for name in names}


def collect_nel_results(nel_out: Path) -> dict:
    found = {}
    for path in sorted(nel_out.rglob("*.json*")):
        if path.stat().st_size > 5 * 1024 * 1024:
            continue
        if path.name in ("results.json", "eval_results.json", "summary.json") or path.suffix == ".jsonl":
            found[str(path.relative_to(nel_out))] = path.stat().st_size
    rewards = []
    for path in nel_out.rglob("*.jsonl"):
        for line in path.read_text(errors="replace").splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict) and "reward" in row:
                rewards.append({"file": path.name, "reward": row.get("reward"),
                                "error": row.get("error") or row.get("model_error")})
    return {"files": found, "rewards": rewards[:20]}


def summarize_recording(path: Path) -> dict:
    rows = [json.loads(line) for line in path.read_text().splitlines() if line.strip()] if path.exists() else []
    statuses: dict[str, int] = {}
    for row in rows:
        key = str(row["response"]["status"])
        statuses[key] = statuses.get(key, 0) + 1
    return {"requests": len(rows), "statuses": statuses,
            "body_bytes": sum(len(row["body_b64"]) * 3 // 4 for row in rows)}


# Verify.
def gold_patch(task_dir: Path) -> str:
    """``tests/config.json`` ``patch`` (WP5: ``solution/solve.sh`` loses a
    trailing blank context line in 76 of the 500 tasks)."""
    return json.loads((task_dir / "tests" / "config.json").read_text())["patch"]


def workspace_tar(patch: str) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for name, data in (("_nel_patch.diff", patch.encode()), ("_nel_mode", b"git-diff\n"),
                           ("_nel_capture_info.txt", b"m1 rig: gold or empty patch\n")):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def make_rig_tls(target: Path, hosts: list[str]) -> None:
    """A throwaway CA and one leaf for ``hosts`` (openssl CLI), used only by
    the ghraw replay inside offline verify sandboxes of this run."""
    import subprocess

    tls = target / "tls"
    tls.mkdir(parents=True, exist_ok=True)
    run = lambda *argv: subprocess.run(argv, check=True, capture_output=True, cwd=tls)  # noqa: E731
    run("openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", "ca.key", "-out", "ca.pem",
        "-days", "2", "-subj", "/CN=d153 m1 rig throwaway CA")
    run("openssl", "req", "-newkey", "rsa:2048", "-nodes", "-keyout", "leaf.key", "-out", "leaf.csr",
        "-subj", f"/CN={hosts[0]}")
    (tls / "ext.cnf").write_text(
        "subjectAltName=" + ",".join(f"DNS:{h}" for h in hosts) + "\n"
        "basicConstraints=CA:FALSE\nkeyUsage=digitalSignature,keyEncipherment\nextendedKeyUsage=serverAuth\n")
    run("openssl", "x509", "-req", "-in", "leaf.csr", "-CA", "ca.pem", "-CAkey", "ca.key", "-CAcreateserial",
        "-out", "leaf.pem", "-days", "2", "-extfile", "ext.cnf")
    (tls / "ca.key").unlink()


async def prefetch_ghraw(sandbox, target: Path) -> dict:
    """Run swebench's own make_test_spec in an online verify sandbox with
    requests.get recorded (``rig_ghraw.py prefetch``) and keep the bytes."""
    await sandbox.put_bytes("/opt/d153rig/rig_ghraw.py", (HERE / "rig_ghraw.py").read_bytes())
    result = await sandbox.exec(
        'export PATH="/root/.local/bin:$PATH" && cd /opt/d153rig && '
        "uv run rig_ghraw.py prefetch /tests/config.json /opt/d153rig/ghraw-out", timeout_sec=900)
    if result.return_code != 0:
        return {"rc": result.return_code, "stderr": result.stderr[-2000:]}
    data = await sandbox.fetch_tar("/opt/d153rig/ghraw-out")
    target.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(data)) as archive:
        for member in archive.getmembers():
            if member.isfile():
                relative = Path(*Path(member.name).parts[1:])
                (target / relative).parent.mkdir(parents=True, exist_ok=True)
                (target / relative).write_bytes(archive.extractfile(member).read())
    index = json.loads((target / "index.json").read_text())
    return {"rc": 0, "index": index}


async def verify_one(env, seed, mgr, label: str, patch: str, out: Path, after=None) -> dict:
    spec = mgr.resolve_spec(seed, base_override=seed.verify_sandbox_spec) or seed.verify_sandbox_spec
    started = time.monotonic()
    sandbox = await mgr.acquire(spec)
    try:
        await sandbox.exec("mkdir -p /output /input", timeout_sec=10)
        local = out / f"{label}-workspace.tar"
        local.write_bytes(workspace_tar(patch))
        await sandbox.upload(local, "/input/workspace.tar")
        applied = await sandbox.exec(seed.apply_cmd, timeout_sec=600)
        result = await env.verify("", "", sandbox=sandbox, **seed.metadata)
        details = result.scoring_details or {}
        extra = await after(sandbox) if after is not None else None
        return {
            "after": extra,
            "label": label, "reward": result.reward, "network": sandbox.network,
            "apply_rc": applied.return_code, "apply_stderr": (applied.stderr or "")[-1500:],
            "test_exit_code": details.get("test_exit_code"), "reward_raw": details.get("reward_raw"),
            "reward_source": details.get("reward_source"),
            "report": details.get("report"), "test_stdout_tail": (details.get("test_stdout") or "")[-3000:],
            "test_stderr_tail": (details.get("test_stderr") or "")[-3000:],
            "seconds": round(time.monotonic() - started, 1),
            "sandbox_notes": {k: v for k, v in getattr(sandbox, "notes", {}).items() if k != "mirror_access_log"},
        }
    finally:
        await mgr.release(sandbox)
        notes = getattr(sandbox, "notes", {})
        for name in ("mirror", "ghraw"):
            if f"{name}_access_log" in notes:
                (out / f"{label}-{name}-access.log").write_text(notes[f"{name}_access_log"])


async def cmd_verify(out: Path) -> int:
    """Online (the reference's condition) then offline, gold and empty."""
    prepare_harbor(out, "swe")
    from nemo_evaluator.environments.registry import get_environment

    data = PINS["datasets"]["swe"]
    env = get_environment(f"harbor://{data['name']}@{data['version']}")
    seed = await env.seed(0)
    task_dir = Path(seed.metadata["task_dir"])
    results = {"task": seed.metadata.get("task_id"), "task_dir_files": sorted(
        str(p.relative_to(task_dir)) for p in task_dir.rglob("*") if p.is_file()),
        "started": stamp(), "expected": {"gold": 1.0, "empty": 0.0}}
    patches = (("gold", gold_patch(task_dir)), ("empty", ""))
    ghraw = out / "ghraw"
    d153 = uses_d153_backend()
    results["backend"] = backend_spec()
    for phase, network in (("online", "public"), ("offline", "none")):
        phase_out = out / phase
        phase_out.mkdir(exist_ok=True)
        options = {"verify_network": network}
        if phase == "offline" and (ghraw / "index.json").exists() and not d153:
            hosts = sorted({urlparse(item["url"]).netloc for item in json.loads((ghraw / "index.json").read_text())})
            if hosts:
                make_rig_tls(ghraw, hosts)
                options["ghraw_dir"] = str(ghraw)
        # The d153 backend: the online phase is mode gate-swe-online (every
        # SWE-V verify public, no mirror), the offline phase mode gate-swe
        # with the WP5 mirror and its own GitHub raw replay.
        mgr = make_manager(2, phase_out, benchmark="swe",
                           mode="gate-swe-online" if phase == "online" else "gate-swe", **options)
        runs = []
        for label, patch in patches:
            after = None
            if phase == "online" and label == "gold" and not d153:
                async def after(sandbox):
                    return await prefetch_ghraw(sandbox, ghraw)
            try:
                runs.append(await verify_one(env, seed, mgr, label, patch, phase_out, after))
            except Exception as error:  # noqa: BLE001
                runs.append({"label": label, "error": f"{type(error).__name__}: {error}"})
            log(f"verify {phase} {label}: {json.dumps({k: runs[-1].get(k) for k in ('reward', 'test_exit_code', 'error')})}")
        results[phase] = {"network": network, "runs": runs, "counters": mgr.counters,
                          "mirror": getattr(mgr.cfg, "mirror_dir", None), "ghraw": options.get("ghraw_dir"),
                          "rewards": [r.get("reward") for r in runs],
                          "ok": [r.get("reward") for r in runs] == [1.0, 0.0]}
        mgr._sync_cleanup()
    results["ok"] = results["online"]["ok"] and results["offline"]["ok"]
    results["finished"] = stamp()
    write_json(out / "verify.json", results)
    return 0 if results["ok"] else 1


# Recordings.
def base_overrides(stub_port: int, out: Path) -> list[str]:
    return [
        f"services.nemotron.url=http://127.0.0.1:{stub_port}/v1/chat/completions",
        f"services.nemotron.model={PINS['served_model']}",
        "benchmarks.0.max_problems=1",
        "benchmarks.0.repeats=1",
        f"output.dir={out / 'nel'}",
    ]


def cmd_record_tb(out: Path) -> int:
    hooks = install_hooks(out)
    harbor = prepare_harbor(out, "tb")
    os.environ.setdefault("POLICY_API_KEY", "rig-placeholder-key")
    os.environ.setdefault("HARBOR_TELEMETRY", "0")
    stub, _ = stub_model.serve_in_thread(
        script=stub_scripts.terminus_script(), record=str(out / "upstream.jsonl"),
        model=PINS["served_model"], seed=1)
    relay_port = free_port(4000)
    relay_server, _ = relay.serve_in_thread(listen=("127.0.0.1", relay_port), upstream=("127.0.0.1", 9),
                                            record=str(out / "client.jsonl"))
    capture = ProxyCapture(relay_server)
    capture.install()

    def rewrite(url: str) -> str:
        parsed = urlparse(url)
        if capture.port and parsed.port == capture.port:
            return parsed._replace(netloc=f"127.0.0.1:{relay_port}").geturl()
        return url

    if uses_d153_backend():
        # The recording relay sits in front of the proxy: the d153 sandbox
        # hands Terminus the proxy URL, rewritten here (recording only).
        backend = importlib.import_module(backend_spec().partition(":")[0])
        original = backend.RsiSandbox.resolved_endpoint_url
        backend.RsiSandbox.resolved_endpoint_url = lambda self, env_var: (
            None if original(self, env_var) is None else rewrite(original(self, env_var)))
    patch_manager_factory(lambda sb: make_manager(
        min(getattr(sb, "concurrency", 2) or 2, 2), out, benchmark="tb",
        agent_network="public", verify_network="public", endpoint_rewrite=rewrite))
    status = run_nel_cli(TB_RECIPE, base_overrides(stub.server_address[1], out), out)
    execs = [json.loads(line) for line in (out / "sandbox" / "execs.jsonl").read_text().splitlines()] \
        if (out / "sandbox" / "execs.jsonl").exists() else []
    captures = [e["stdout_bytes"] for e in execs if e.get("capture_pane")]
    summary = {
        "status": status, "hooks": hooks, "harbor": harbor, "rig_files_sha256": rig_files_sha256(),
        "relay_port": relay_port, "proxy_port": capture.port, "proxy_kwargs": capture.kwargs,
        "client": summarize_recording(out / "client.jsonl"),
        "upstream": summarize_recording(out / "upstream.jsonl"),
        "stub_steps": stub.script.log,
        "capture_bytes_per_episode": captures,
        "capture_bytes_max": max(captures) if captures else None,
        "execs": len(execs), "exec_stdout_bytes_max": max((e["stdout_bytes"] for e in execs), default=None),
        "staged_commands": sum(1 for e in execs if e.get("staged")),
        "nel": collect_nel_results(out / "nel"),
        "finished": stamp(),
    }
    write_json(out / "record-tb.json", summary)
    stub.shutdown()
    relay_server.shutdown()
    summary["ok_conditions"] = {
        "two_context_errors": summary["client"]["statuses"].get("400") == 2,
        "summarization_subagents": all(name in stub.script.log for name in ("summary", "questions", "answers")),
        "completed": status.get("exit") == 0,
    }
    write_json(out / "record-tb.json", summary)
    ok = all(summary["ok_conditions"].values())
    return 0 if ok else 1


def _oh_bundle(work: Path, kwargs: dict, recorder_port: int) -> Path:
    bundle = Path(tempfile.mkdtemp(prefix="d153rec-"))
    (bundle / "bin").mkdir()
    shutil.copy2(work / "bin" / "uv", bundle / "bin" / "uv")
    nel = bundle / "nel"
    nel.mkdir()
    for name in ("pyproject.toml", "README.md", "LICENSE"):
        if (work / "src" / "nel" / name).exists():
            shutil.copy2(work / "src" / "nel" / name, nel / name)
    for sub in ("src", "harbor_datasets"):
        shutil.copytree(work / "src" / "nel" / sub, nel / sub, ignore=shutil.ignore_patterns("__pycache__"))
    for name in ("stub_model.py", "recorder.py", "proxy_boot.py"):
        shutil.copy2(HERE / name, bundle / name)
    (bundle / "logs").mkdir()
    (bundle / "script.json").write_text(json.dumps(stub_scripts.openhands_script()))
    proxy_kwargs = dict(kwargs)
    proxy_kwargs.pop("model_traffic_store_id", None)
    proxy_kwargs["upstream_url"] = f"http://127.0.0.1:{IN_SANDBOX_STUB_PORT}/v1/chat/completions"
    proxy_kwargs["port"] = IN_SANDBOX_PROXY_PORT
    proxy_kwargs["listen_host"] = "127.0.0.1"
    (bundle / "proxy.json").write_text(json.dumps(proxy_kwargs))
    pins_file = work / "src" / "oh-runtime.pins"
    pins = []
    if pins_file.exists():
        pins = [line.strip() for line in pins_file.read_text().splitlines()
                if re.match(r"^[A-Za-z0-9_.\-\[\]]+==[^\s;\\]+$", line.strip())]
    if not any(p.lower().startswith("pip==") for p in pins):
        pins.append("pip==26.1.2")
    (bundle / "oh-pins.txt").write_text("\n".join(pins) + "\n")
    (bundle / "ports.json").write_text(json.dumps({"recorder": recorder_port, "proxy": IN_SANDBOX_PROXY_PORT,
                                                   "stub": IN_SANDBOX_STUB_PORT}))
    return bundle


def cmd_record_oh(out: Path) -> int:
    if uses_d153_backend():
        write_json(out / "record-oh.json", {"refused": backend_spec(), "reason": (
            "the OpenHands recording stack is installed online in a public agent sandbox, which the d153 backend "
            "refuses by design; recordings keep the rig driver, and the production path is trial.py")})
        log("record-oh: refusing the d153 backend (see record-oh.json)")
        return 2
    hooks = install_hooks(out)
    harbor = prepare_harbor(out, "swe")
    os.environ.setdefault("POLICY_API_KEY", "rig-placeholder-key")
    os.environ.setdefault("HARBOR_TELEMETRY", "0")
    work = work_dir()
    job_stub, _ = stub_model.serve_in_thread(script={"steps": []}, record=str(out / "job-upstream.jsonl"),
                                            model=PINS["served_model"])
    capture = ProxyCapture()
    capture.install()
    stack = {}

    async def on_agent_ready(sandbox):
        session_url = sandbox._endpoints.get("MODEL_BASE_URL") or ""
        port = urlparse(session_url).port or capture.port
        started = time.monotonic()
        bundle = _oh_bundle(work, capture.kwargs or {}, port)
        await sandbox.put_tree(bundle, REC)
        install = await sandbox.raw_exec(["/bin/sh", "-c",
            f"export UV_CACHE_DIR={REC}/cache UV_PYTHON_INSTALL_DIR={REC}/python && "
            f"{REC}/bin/uv venv --python 3.12 {REC}/venv && "
            f"{REC}/bin/uv pip install --python {REC}/venv/bin/python --exclude-newer {PINS['cutoff_T']} {REC}/nel"],
            timeout=900)
        stack["install"] = {"rc": install.return_code, "stderr_tail": install.stderr[-1500:],
                            "seconds": round(time.monotonic() - started, 1)}
        if install.return_code != 0:
            raise RuntimeError(f"recording stack install failed: {install.stderr[-800:]}")
        py = f"{REC}/venv/bin/python"
        mgr = sandbox._mgr
        procs = {
            "stub": [py, "-I", f"{REC}/stub_model.py", "--port", str(IN_SANDBOX_STUB_PORT),
                     "--script", f"{REC}/script.json", "--record", f"{REC}/logs/upstream.jsonl",
                     "--model", PINS["served_model"], "--seed", "1"],
            "proxy": [py, f"{REC}/proxy_boot.py", f"{REC}/proxy.json", f"{REC}/logs/proxy.port"],
            "recorder": [py, "-I", f"{REC}/recorder.py", "--listen-port", str(port), "--upstream-port",
                         str(IN_SANDBOX_PROXY_PORT), "--record", f"{REC}/logs/client.jsonl"],
        }
        # Stub and proxy first, checked on their own ports, so the
        # recording relay only ever sees the scaffold's traffic.
        for name in ("stub", "proxy"):
            sandbox.background[name] = await mgr.call("exec_start", sandbox.env_id, "main", procs[name])
        health = await sandbox.raw_exec([py, "-I", "-c",
            "import time,urllib.request as u\n"
            "for i in range(240):\n"
            f"  try:\n    print(u.urlopen('http://127.0.0.1:{IN_SANDBOX_PROXY_PORT}/health', timeout=2).read().decode())\n"
            f"    u.urlopen('http://127.0.0.1:{IN_SANDBOX_STUB_PORT}/health', timeout=2); break\n"
            "  except Exception as e:\n    time.sleep(0.5)\n"
            "else:\n  raise SystemExit(1)\n"], timeout=150)
        sandbox.background["recorder"] = await mgr.call("exec_start", sandbox.env_id, "main", procs["recorder"])
        ready = await sandbox.raw_exec([py, "-I", "-c",
            "import socket,time\n"
            "for i in range(100):\n"
            f"  try:\n    socket.create_connection(('127.0.0.1', {port}), 1).close(); break\n"
            "  except OSError:\n    time.sleep(0.2)\n"
            "else:\n  raise SystemExit(1)\n"], timeout=60)
        stack["recorder_ready"] = ready.return_code == 0
        stack["health"] = {"rc": health.return_code, "stdout": health.stdout.strip()}
        if health.return_code != 0:
            raise RuntimeError("recording stack did not come up")
        sandbox._extra_env["PIP_CONSTRAINT"] = f"{REC}/oh-pins.txt"
        stack["ready_seconds"] = round(time.monotonic() - started, 1)
        stack["session_url"] = session_url

    async def before_stop(sandbox):
        if sandbox.phase != "agent":
            return
        data = await sandbox.fetch_tar(f"{REC}/logs")
        target = out / "recording"
        target.mkdir(exist_ok=True)
        with tarfile.open(fileobj=io.BytesIO(data)) as archive:
            for member in archive.getmembers():
                if member.isfile():
                    (target / Path(member.name).name).write_bytes(archive.extractfile(member).read())

    cls = _load(RIG_BACKEND)
    patch_manager_factory(lambda sb: cls(
        min(getattr(sb, "concurrency", 2) or 2, 2),
        rig_config(out, agent_network="public", verify_network="none",
                   on_agent_ready=on_agent_ready, before_stop=before_stop, lifetime_sec=3300),
        PINS["shape"]))
    status = run_nel_cli(SWE_RECIPE, base_overrides(job_stub.server_address[1], out), out)
    summary = {
        "status": status, "hooks": hooks, "harbor": harbor, "stack": stack, "rig_files_sha256": rig_files_sha256(),
        "proxy_kwargs": capture.kwargs, "job_proxy_port": capture.port,
        "client": summarize_recording(out / "recording" / "client.jsonl"),
        "upstream": summarize_recording(out / "recording" / "upstream.jsonl"),
        "nel": collect_nel_results(out / "nel"),
        "finished": stamp(),
    }
    write_json(out / "record-oh.json", summary)
    job_stub.shutdown()
    return 0 if summary["client"]["requests"] >= 200 else 1


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("command", choices=("verify", "record-tb", "record-oh"))
    parser.add_argument("--out", required=True)
    args = parser.parse_args(argv)
    out = Path(args.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    if args.command == "verify":
        return asyncio.run(cmd_verify(out))
    if args.command == "record-tb":
        return cmd_record_tb(out)
    return cmd_record_oh(out)


if __name__ == "__main__":
    sys.exit(main())
