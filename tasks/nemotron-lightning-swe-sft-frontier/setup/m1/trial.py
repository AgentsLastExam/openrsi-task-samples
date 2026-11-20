#!/usr/bin/env python3
"""One trial of an M1 scenario through the production shard path.

Runs in the rig's NeMo Evaluator venv inside a rig job (``scenarios.py``
starts it), as one shard process of DESIGN_v3 2.5 would run:

1. the shard environment of 2.5 (everything else unset) with the
   benchmark's dataset staged as WP7 stages it (only the trial's task is
   extracted from the WP9 tar into ``$HARBOR_DATASETS_DIR/<cache_dir>``);
2. ``entry.load_package`` and ``register.install(<d153nel>/nel-pins.json)``
   (I5: pin check, then hooks H1 to H4);
3. ``configgen.make_config(benchmark, dataset, 1, 0, out)`` (I7) and
   ``entry.check_config`` on it;
4. from the ``gym/`` directory, NeMo Evaluator's own CLI ``eval run``,
   in this process, so H1 builds ``RsiSandboxManager(concurrency,
   BackendConfig)`` (I1) from ``$D153_SANDBOX_CONFIG`` with the WP4 layers,
   the WP5 mirror and the WP3 relay, and the adapter proxy NeMo Evaluator
   starts carries the recipe chain plus ``d153_ledger_tag``.

The model is the stub (``stub_model.py``) on ``127.0.0.1:8000``, the URL
configgen writes; only when that port is taken does the trial pass
``-O services.nemotron.url=...`` (recorded). Everything the rig adds is an
observer that records and passes arguments and results through unchanged,
or a test only action named in ``RIG_DIFFERENCES`` and in the trial report.

Kinds (DESIGN_v3 12.1 item 5):

``a-main``  scenario A: OpenHands against the stub (reasoning, tool calls,
            the gold patch, a 400 context error) through relayd and the
            real proxy; T4 census, T5, T7 and T8 data.
``a-t3``    scenario A, T3: the recorded fixture's own script and seed, so
            the upstream and client sequences can be compared with the
            direct recording (``t3.py``).
``a-t6``    scenario A, T6: a stalled model call past a test only agent
            timeout (never a measurement).
``b``       scenario B: Terminus 2 on the TB2.1 task with the fixture's
            script (two 400 context errors, summarization).
``c``       scenario C: relay faults in one OpenHands trial.

Writes ``trial.json`` (summary for ``scenarios.py``) and raw files below
``--out``: the stub's upstream recording, the relay's proxy exchanges,
per exec records, the backend's records, the ledger log, the NeMo
Evaluator output and log, and for ``a-main`` the census files.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
import importlib
import importlib.util
import io
import json
import logging
import os
import re
import shlex
import socket
import sys
import tarfile
import tempfile
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from common import PINS, TASK_ROOT, load_site, log, sha256_bytes, sha256_file, stamp, write_json  # noqa: E402
import rigdata  # noqa: E402
import scenario_scripts  # noqa: E402
import stub_model  # noqa: E402
import stub_scripts  # noqa: E402

LIB = TASK_ROOT / "environment" / "tools" / "d153nel"
ASSETS = TASK_ROOT / "tests" / "assets"
PY311 = "/opt/miniconda3/bin/python3.11"
VENV_PY = "/opt/openhands-sdk-venv/bin/python"
CENSUS_DIR = "/opt/d153census"
STUB_PORT = 8000
# T6 only: the agent timeout cap of the stall trial. Test only, never a
# measurement (DESIGN_v3 12.1 item 5).
T6_AGENT_TIMEOUT = 150
TAIL = 1500

KINDS = {
    "a-main": {"benchmark": "swe", "dataset": "mini", "script": "a", "seed": 0, "census": True},
    "a-t3": {"benchmark": "swe", "dataset": "mini", "script": "fixture-openhands", "seed": 1, "http_capture": True},
    "a-t6": {"benchmark": "swe", "dataset": "mini", "script": "a-t6", "seed": 0,
             "overrides": [f"benchmarks.0.solver.max_agent_timeout={T6_AGENT_TIMEOUT}"]},
    "c": {"benchmark": "swe", "dataset": "mini", "script": "c", "seed": 0},
    "b": {"benchmark": "tb", "dataset": "tb21", "script": "fixture-terminus", "seed": 1, "stream_probe": True},
}

RIG_DIFFERENCES = [
    "The model is the stub of stub_model.py (vLLM 0.26.0 response format), not vLLM; its usage numbers "
    "and every timing are stub values, never model measurements.",
    "The trial's split lists only the trial's task: a copy of the WP9 registry override shards whose entry "
    "for that split keeps that one task, and the cache holds only that task (WP7 stages the whole split), so "
    "NeMo Evaluator's cache check finds every listed task and evaluates exactly one.",
    "Observers wrap RsiSandbox.start, stop and exec, RelayChannel._http and start_adapter_proxy to record; "
    "they pass arguments and results through unchanged.",
    "HARBOR_TELEMETRY=0 and PYTHONDONTWRITEBYTECODE=1 are added to the shard environment because the rig "
    "job, unlike the Judge, has network access and reads the endpoint's client modules from node scratch.",
    "The relay census, layers, mirror, hooks and configgen are the branch's code; the layer artifacts and the "
    "mirror files come from operator storage and are checked against the committed layers.json and lock.",
]
KIND_DIFFERENCES = {
    "a-main": ["Test only, in the agent sandbox: a census sampler process (/proc/net and the run_agent.py "
               "environment) and a Python audit hook in the OpenHands venv (a .pth file) that logs socket "
               "connects and name lookups; after the agent run, two litellm model info lookups (T7)."],
    "a-t3": ["Test only, in the agent sandbox: the same audit hook module, which here also tees the bytes "
             "httpx sends and receives in each OpenHands venv process (HTTPTransport.handle_request, the response "
             "stream passed through unchanged), so the client side of the relay is recorded inside the sandbox."],
    "a-t6": [f"Test only: benchmarks.0.solver.max_agent_timeout={T6_AGENT_TIMEOUT} caps the agent timeout so "
             "the stall trial ends in minutes (T6 is never a measurement)."],
    "b": ["Test only: one stream probe exec in the TB2.1 sandbox before the agent starts."],
    "c": ["Test only fault injection: one dropped relay request frame (RelayChannel.inject_gap), relayd killed "
          "with SIGKILL inside the sandbox while a call is in flight, one oversized stub answer."],
}

KILL_RELAYD = (
    "import os, signal\n"
    "killed = []\n"
    "for pid in os.listdir('/proc'):\n"
    "    if not pid.isdigit():\n"
    "        continue\n"
    "    try:\n"
    "        cmd = open('/proc/%s/cmdline' % pid, 'rb').read()\n"
    "    except OSError:\n"
    "        continue\n"
    "    if b'relayd.py\\x00run\\x00' in cmd:\n"
    "        os.kill(int(pid), signal.SIGKILL)\n"
    "        killed.append(int(pid))\n"
    "print(killed)\n"
)

# The census of the agent sandbox (T4, T5). The sampler runs with the
# image's python3.11 (-I -S, standard library), outside the agent's
# process tree; the audit hook runs in every OpenHands venv process.
CENSUS_SAMPLER = r'''
import json, os, socket, struct, sys, time
OUT = sys.argv[1]
STATES = {"01": "ESTABLISHED", "02": "SYN_SENT", "03": "SYN_RECV", "04": "FIN_WAIT1", "05": "FIN_WAIT2",
          "06": "TIME_WAIT", "07": "CLOSE", "08": "CLOSE_WAIT", "09": "LAST_ACK", "0A": "LISTEN", "0B": "CLOSING"}

def addr(text, v6):
    host, port = text.split(":")
    raw = bytes.fromhex(host)
    if v6:
        raw = b"".join(raw[i:i + 4][::-1] for i in range(0, 16, 4))
        ip = socket.inet_ntop(socket.AF_INET6, raw)
    else:
        ip = socket.inet_ntop(socket.AF_INET, raw[::-1])
    return ip, int(port, 16)

def local_ip(ip):
    return ip.startswith("127.") or ip in ("0.0.0.0", "::", "::1") or ip.startswith("::ffff:127.")

def owners(inodes):
    found = {}
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            for fd in os.listdir("/proc/%s/fd" % pid):
                link = os.readlink("/proc/%s/fd/%s" % (pid, fd))
                if link.startswith("socket:[") and link[8:-1] in inodes:
                    cmd = open("/proc/%s/cmdline" % pid, "rb").read().replace(b"\0", b" ")[:300]
                    found[link[8:-1]] = [int(pid), cmd.decode("utf-8", "replace")]
        except OSError:
            continue
    return found

seen, agents, started, samples, listening = {}, {}, time.time(), 0, set()
deadline = started + 3 * 3600
while not os.path.exists(os.path.join(OUT, "stop")) and time.time() < deadline:
    new = set()
    rows = []
    for name, proto, v6 in (("tcp", "tcp", False), ("tcp6", "tcp", True), ("udp", "udp", False), ("udp6", "udp", True)):
        try:
            lines = open("/proc/net/" + name).read().splitlines()[1:]
        except OSError:
            continue
        for line in lines:
            parts = line.split()
            rows.append((proto, parts, v6))
            if proto == "tcp" and parts[3] == "0A":
                listening.add(addr(parts[1], v6)[1])
    for proto, parts, v6 in rows:
        (lip, lport), (rip, rport) = addr(parts[1], v6), addr(parts[2], v6)
        if rport == 0 or local_ip(rip):
            continue
        key = "%s %s:%d -> %s:%d" % (proto, lip, lport, rip, rport)
        entry = seen.get(key)
        if entry is None:
            entry = seen[key] = {"first": time.time(), "states": [], "inode": parts[9],
                                 "inbound": proto == "tcp" and lport in listening, "remote_port": rport}
            new.add(parts[9])
        entry["last"] = time.time()
        state = STATES.get(parts[3], parts[3])
        if state not in entry["states"]:
            entry["states"].append(state)
    if new:
        found = owners(new)
        for entry in seen.values():
            if entry["inode"] in found:
                entry["owner"] = found[entry["inode"]]
    if samples % 10 == 0:
        for pid in os.listdir("/proc"):
            if not pid.isdigit() or pid in agents:
                continue
            try:
                cmd = open("/proc/%s/cmdline" % pid, "rb").read()
            except OSError:
                continue
            if b"/installed-agent/run_agent.py" in cmd and b"python" in cmd.split(b"\0")[0]:
                try:
                    env = open("/proc/%s/environ" % pid, "rb").read().split(b"\0")
                except OSError:
                    env = []
                agents[pid] = {"seen": time.time(), "argv0": cmd.split(b"\0")[0].decode("utf-8", "replace"),
                               "environ": [e.decode("utf-8", "replace") for e in env if e]}
        with open(os.path.join(OUT, "sampler.json.tmp"), "w") as f:
            json.dump({"started": started, "updated": time.time(), "samples": samples, "remote": seen,
                       "run_agent": agents, "listening": sorted(listening)}, f)
        os.replace(os.path.join(OUT, "sampler.json.tmp"), os.path.join(OUT, "sampler.json"))
    samples += 1
    time.sleep(0.1)
with open(os.path.join(OUT, "sampler.json"), "w") as f:
    json.dump({"started": started, "updated": time.time(), "samples": samples, "remote": seen,
               "run_agent": agents, "listening": sorted(listening), "stopped": True}, f)
'''

CENSUS_HOOK = r'''
"""d153 M1 rig census (test only): logs socket connects and name lookups
of this Python process to /opt/d153census/py-<pid>.jsonl."""
import json as _json, os as _os, sys as _sys, time as _time
_EVENTS = {"socket.connect", "socket.getaddrinfo", "socket.gethostbyname", "socket.gethostbyaddr",
           "socket.sendto", "socket.sendmsg", "http.client.connect", "urllib.Request"}
_PATH = "/opt/d153census/py-%d.jsonl"

def _note(record):
    try:
        fd = _os.open(_PATH % _os.getpid(), _os.O_WRONLY | _os.O_APPEND | _os.O_CREAT, 0o644)
        try:
            _os.write(fd, (_json.dumps(record) + "\n").encode())
        finally:
            _os.close(fd)
    except Exception:
        pass

def _hook(event, args):
    if event in _EVENTS:
        try:
            shown = args[1:] if event in ("socket.connect", "socket.sendto", "socket.sendmsg", "http.client.connect") else args
            _note({"t": _time.time(), "event": event, "args": [repr(a)[:300] for a in shown]})
        except Exception:
            pass

try:
    _note({"t": _time.time(), "event": "start",
           "cmdline": open("/proc/self/cmdline", "rb").read().replace(b"\0", b" ").decode("utf-8", "replace")[:500]})
    _sys.addaudithook(_hook)
except Exception:
    pass

# T3 (only when the marker file exists): the bytes httpx sends and the
# bytes it receives, per exchange, recorded beside the census.
if _os.path.exists("/opt/d153census/http_capture"):
    try:
        import base64 as _b64
        import httpx as _httpx

        _HTTP = "/opt/d153census/http-%d.jsonl"
        _original = _httpx.HTTPTransport.handle_request

        def _write_http(record):
            try:
                fd = _os.open(_HTTP % _os.getpid(), _os.O_WRONLY | _os.O_APPEND | _os.O_CREAT, 0o644)
                try:
                    _os.write(fd, (_json.dumps(record) + "\n").encode())
                finally:
                    _os.close(fd)
            except Exception:
                pass

        def _raw(headers):
            return [[k.decode("latin-1"), v.decode("latin-1")] for k, v in headers.raw]

        def _handle_request(self, request):
            record = {"t": _time.time(), "method": request.method, "url": str(request.url),
                      "headers": _raw(request.headers), "body_b64": _b64.b64encode(request.content).decode()}
            try:
                response = _original(self, request)
            except Exception as error:
                record["error"] = "%s: %s" % (type(error).__name__, error)
                _write_http(record)
                raise
            inner, chunks = response.stream, []

            class _Tee(_httpx.SyncByteStream):
                def __iter__(self_):
                    for chunk in inner:
                        chunks.append(chunk)
                        yield chunk

                def close(self_):
                    try:
                        inner.close()
                    finally:
                        record["response"] = {"status": response.status_code, "headers": _raw(response.headers),
                                              "body_b64": _b64.b64encode(b"".join(chunks)).decode()}
                        _write_http(record)

            response.stream = _Tee()
            return response

        _httpx.HTTPTransport.handle_request = _handle_request
        _note({"t": _time.time(), "event": "http_capture"})
    except Exception as _error:
        _note({"t": _time.time(), "event": "http_capture_failed", "error": repr(_error)})
'''

T7_SCRIPT = r'''
import importlib.metadata, json, sys, time
mode, map_path, model, base = sys.argv[1:5]
t0 = time.time()
import litellm
imported = time.time() - t0
if mode == "remote":
    with open(map_path) as f:
        litellm.model_cost = json.load(f)
from openhands.sdk.llm.utils.model_info import get_litellm_model_info
info = get_litellm_model_info(None, base, model)
print(json.dumps({"mode": mode, "litellm": importlib.metadata.version("litellm"), "import_seconds": round(imported, 2),
                  "entries": len(litellm.model_cost), "model": model, "info": info}, default=str, sort_keys=True))
'''


# Staging.


def gold_patch(task_dir: Path) -> str:
    """The instance's gold patch from ``tests/config.json`` (WP5 found that
    ``solution/solve.sh`` loses a trailing blank context line in 76 of 500
    tasks)."""
    return json.loads((task_dir / "tests" / "config.json").read_text())["patch"]


def stage_dataset(dataset: str, task: str, root: Path) -> Path:
    """Extract one task of a WP9 split from its tar into the split's NeMo
    Evaluator cache directory; returns the task directory."""
    split = json.loads((ASSETS / "splits.json").read_text())["datasets"][dataset]
    if task not in split["ids"]:
        raise SystemExit(f"{task} is not in split {dataset}")
    target = root / split["cache_dir"]
    if (target / task).exists():
        return target / task
    target.mkdir(parents=True, exist_ok=True)
    with tarfile.open(ASSETS / split["tar"]) as archive:
        members = [m for m in archive.getmembers() if m.name.split("/", 1)[0] == task]
        archive.extractall(target, members=members, filter="data")
    return target / task


def rig_overrides(dataset: str, task: str, target: Path) -> Path:
    """Copies of the WP9 registry override shards in which the split's entry
    lists only ``task`` (NeMo Evaluator downloads every listed task that is
    missing from the cache, so the listing must match the staged cache)."""
    split = json.loads((ASSETS / "splits.json").read_text())["datasets"][dataset]
    target.mkdir(parents=True, exist_ok=True)
    found = 0
    for source in sorted((ASSETS / "harbor" / "overrides").glob("*.json")):
        entries = json.loads(source.read_text())
        for entry in entries:
            if entry.get("name") == split["registry_name"] and entry.get("version") == split["version"]:
                entry["tasks"] = [item for item in entry["tasks"] if item.get("name") == task]
                found += len(entry["tasks"])
        (target / source.name).write_text(json.dumps(entries, indent=1) + "\n")
    if found != 1:
        raise SystemExit(f"split {dataset} has no override entry listing {task} (found {found})")
    return target


def backend_config(benchmark: str, records: Path, dirs: dict) -> dict:
    """The ``D153_SANDBOX_CONFIG`` document (I1) of a rig trial."""
    common = {"pins_path": str(ASSETS / "images.json"), "records_dir": str(records), "mode": "smoke"}
    if benchmark == "swe":
        return {**common, "benchmark": "swe", "relay": True, "agent_network": "none",
                "verify_network_default": "none", "layers_dir": str(dirs["layers"]),
                "mirror_dir": str(dirs["mirror"]),
                "network_allowed_path": str(ASSETS / "network-grade-allowed.json"),
                "network_grade_path": str(ASSETS / "network-grade.json")}
    return {**common, "benchmark": "tb", "relay": False, "agent_network": "public",
            "verify_network_default": "public"}


SHARD_ENV_KEYS = ("PATH", "RSI_SANDBOX_SOCKET", "RSI_SANDBOX_TOKEN", "RSI_SANDBOX_PYTHONPATH")


def shard_environment(out: Path, datasets: Path, config: Path, records: Path, ledger: Path, dirs: dict,
                      overrides: Path) -> dict:
    """DESIGN_v3 2.5 shard environment (complete list) plus the rig's two
    additions (RIG_DIFFERENCES) and WP5's mirror work directory knob."""
    env = {key: os.environ[key] for key in SHARD_ENV_KEYS if key in os.environ}
    env.update({
        "HOME": str(out / "home"),
        "HARBOR_DATASETS_DIR": str(datasets),
        "HARBOR_REGISTRY": str(ASSETS / "harbor" / "registry.json"),
        "HARBOR_REGISTRY_OVERRIDE_DIR": str(overrides),
        "HARBOR_TASK_OVERLAY_DIR": str(ASSETS / "harbor" / "overlays"),
        "D153_SANDBOX_CONFIG": str(config),
        "D153_LEDGER_LOG": str(ledger),
        "D153_RECORDS_DIR": str(records),
        "HF_HUB_OFFLINE": "1",
        "D153_MIRROR_WORK": str(dirs["mirror_work"]),
        "HARBOR_TELEMETRY": "0",
        "PYTHONDONTWRITEBYTECODE": "1",
        "CUDA_VISIBLE_DEVICES": "",
    })
    (out / "home").mkdir(parents=True, exist_ok=True)
    return env


def port_free(port: int) -> bool:
    with socket.socket() as probe:
        try:
            probe.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


def load_entry():
    spec = importlib.util.spec_from_file_location("d153nel_entry", LIB / "entry.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# Observers.


class Observer:
    """Records what the backend, the relay and the proxy do in this shard
    process; adds the test only steps of the trial kind."""

    def __init__(self, out: Path, kind: str, package: str, *, census: bool = False, http_capture: bool = False,
                 stream_probe: bool = False, litellm_map: Path | None = None) -> None:
        self.out = out
        self.kind = kind
        self.backend = importlib.import_module(f"{package}.backend")
        self.channel_module = importlib.import_module(f"{package}.relay.channel")
        self.frames = importlib.import_module(f"{package}.relay.frames")
        self.register = importlib.import_module(f"{package}.register")
        self.census = census
        self.http_capture = http_capture
        self.stream_probe = stream_probe
        self.task: str | None = None
        self.litellm_map = litellm_map
        self.loop: asyncio.AbstractEventLoop | None = None
        self.agent = None
        self.sandboxes: list[dict] = []
        self.agent_run: dict | None = None
        self.captured_diffs: list[str] = []
        self.patch_outputs: list[str] = []
        self.shim_outputs: list[str] = []
        self.proxy: dict = {}
        self.extra: dict = {}
        self._lock = threading.Lock()
        self._seq = 0

    def _append(self, name: str, record: dict) -> None:
        line = json.dumps(record, sort_keys=True, default=str) + "\n"
        with self._lock:
            with open(self.out / name, "a", encoding="utf-8") as stream:
                stream.write(line)

    # Install.
    def install(self) -> None:
        cls = self.backend.RsiSandbox
        original_start, original_stop, original_exec = cls.start, cls.stop, cls.exec
        observer = self

        async def start(sandbox, *args, **kwargs):
            await original_start(sandbox, *args, **kwargs)
            observer.loop = asyncio.get_running_loop()
            try:
                await observer.after_start(sandbox, original_exec)
            except Exception as error:  # noqa: BLE001 (recorded; the check that needs it fails)
                observer.extra.setdefault("observer_errors", []).append(f"after_start: {type(error).__name__}: {error}")

        async def stop(sandbox, *args, **kwargs):
            try:
                if sandbox.is_running:
                    await observer.before_stop(sandbox)
            except Exception as error:  # noqa: BLE001
                observer.extra.setdefault("observer_errors", []).append(f"before_stop: {type(error).__name__}: {error}")
            return await original_stop(sandbox, *args, **kwargs)

        async def exec_(sandbox, command, timeout_sec=180, *, cwd=None, env=None, user=None):
            return await observer.on_exec(original_exec, sandbox, command, timeout_sec, cwd, env, user)

        cls.start, cls.stop, cls.exec = start, stop, exec_

        channel_cls = self.channel_module.RelayChannel
        original_http = channel_cls._http

        async def http(channel, req):
            started = time.time()
            status, lines, body = await original_http(channel, req)
            observer.on_http(channel, req, status, lines, body, started)
            return status, lines, body

        channel_cls._http = http

        import nemo_evaluator.adapters.proxy as proxy

        original_proxy = proxy.start_adapter_proxy

        def start_adapter_proxy(**kwargs):
            handle = original_proxy(**kwargs)
            observer.proxy = {"kwargs": json.loads(json.dumps(kwargs, default=str)), "port": handle.port}
            return handle

        proxy.start_adapter_proxy = start_adapter_proxy

    # Sandboxes.
    def _sid(self, sandbox) -> str | None:
        url = sandbox.resolved_endpoint_url("MODEL_BASE_URL") or ""
        match = re.search(r"/s/([0-9a-f]+)", url)
        return match.group(1) if match else None

    async def after_start(self, sandbox, original_exec) -> None:
        record = {"t": time.time(), "phase": sandbox.phase, "task": sandbox.task, "env_id": sandbox.env_id,
                  "network": sandbox.network, "sid": self._sid(sandbox), "shell": sandbox._shell,
                  "login_path": sandbox.login_env.get("PATH"), "login_keys": sorted(sandbox.login_env),
                  "extra_env_keys": sorted(sandbox._extra_env), "setup_seconds": sandbox.setup_seconds,
                  "relay": sandbox._relay is not None}
        self.sandboxes.append(record)
        self._append("observer.jsonl", {"event": "start", **record})
        if self.task is not None and sandbox.task != self.task:
            # A rig trial evaluates exactly one task; anything else is a
            # staging fault, stopped before it can start more sandboxes.
            raise SystemExit(f"trial sandbox for {sandbox.task}, expected only {self.task}")
        if sandbox.phase == "agent":
            self.agent = sandbox
            if self.census or self.http_capture:
                await self.install_census(sandbox)
            if self.stream_probe:
                probe = await original_exec(sandbox, "echo d153-probe-out; echo d153-probe-err >&2; exit 7",
                                            timeout_sec=60)
                self.extra["stream_probe"] = [probe.stdout, probe.stderr, probe.return_code]

    async def before_stop(self, sandbox) -> None:
        self._append("observer.jsonl", {"event": "stop", "t": time.time(), "phase": sandbox.phase,
                                        "env_id": sandbox.env_id})
        if sandbox.phase == "agent" and (self.census or self.http_capture):
            await self.collect_census(sandbox)

    async def on_exec(self, original_exec, sandbox, command, timeout_sec, cwd, env, user):
        staged_before = sandbox.counters.get("staged", 0)
        started = time.monotonic()
        argv_bytes = control_bytes = None
        try:
            shell_cmd = self.backend.ecs_shell_command(command, cwd, env, user)
            prefix = [self.backend.ENV_BIN, "-i",
                      *[f"{k}={v}" for k, v in {**sandbox._login_env, **sandbox._extra_env}.items()]]
            argv = prefix + [sandbox._shell, "-c", shell_cmd]
            argv_bytes = self.backend.argv_bytes(argv)
            control_bytes = self.backend.control_bytes(argv)
        except Exception:  # noqa: BLE001 (what cannot be measured is left out)
            pass
        record = {"t": time.time(), "phase": sandbox.phase, "task": sandbox.task, "env_id": sandbox.env_id,
                  "cmd_head": command[:240], "cmd_bytes": len(command.encode("utf-8", "surrogateescape")),
                  "argv_bytes": argv_bytes, "control_bytes": control_bytes, "timeout": timeout_sec,
                  "cwd": cwd, "user": user, "env_keys": sorted(env or {}),
                  "h4": command == self.register.REWARD_REMOVE_CMD, "test_sh": "/tests/test.sh" in command,
                  "run_agent": "/installed-agent/run_agent.py" in command and "--instruction=" in command,
                  "capture": "capture-pane" in command}
        if record["run_agent"] and self.agent_run is None:
            self.agent_run = {"command": command, "cwd": cwd, "env": dict(env or {}), "user": user,
                              "login": dict(sandbox._login_env), "extra": dict(sandbox._extra_env),
                              "shell": sandbox._shell}
        try:
            result = await original_exec(sandbox, command, timeout_sec, cwd=cwd, env=env, user=user)
        except BaseException as error:
            record.update(error=f"{type(error).__name__}: {error}"[:500], seconds=round(time.monotonic() - started, 3))
            self._append("execs.jsonl", record)
            raise
        stdout, stderr = result.stdout or "", result.stderr or ""
        record.update(rc=result.return_code, out_bytes=len(stdout.encode("utf-8", "surrogateescape")),
                      err_bytes=len(stderr.encode("utf-8", "surrogateescape")),
                      staged=sandbox.counters.get("staged", 0) - staged_before,
                      seconds=round(time.monotonic() - started, 3))
        if not record["capture"]:
            record.update(out_tail=stdout[-TAIL:], err_tail=stderr[-TAIL:])
        if command.startswith("cd /testbed && git diff HEAD"):
            self.captured_diffs.append(stdout)
        if command.startswith("echo ") and command.endswith("| base64 -d | python3"):
            self.patch_outputs.append({"rc": result.return_code, "out": stdout.strip()[-600:]})
        if "no shim needed" in stdout or "Shimmed python3" in stdout:
            self.shim_outputs.append(stdout.strip())
        self._append("execs.jsonl", record)
        return result

    def on_http(self, channel, req, status, lines, body, started) -> None:
        framed = self.frames.framed_headers(lines, status, len(body))
        self._append("relay-http.jsonl", {
            "t": started, "seconds": round(time.time() - started, 3), "sid": channel.sid,
            "method": req.method, "target": req.target, "version": req.version, "headers": list(req.headers),
            "body_b64": base64.b64encode(req.body).decode(), "body_sha256": sha256_bytes(req.body),
            "response": {"status": status, "headers": list(lines), "framed_headers": list(framed),
                         "body_b64": base64.b64encode(body).decode(), "body_sha256": sha256_bytes(body)}})

    # Census (a-main).
    async def install_census(self, sandbox) -> None:
        broker, env_id = sandbox._mgr.broker, sandbox.env_id
        found = await broker.run(env_id, ["/bin/sh", "-c", "ls -d /opt/openhands-sdk-venv/lib/python3*/site-packages"],
                                 timeout_sec=60)
        site = found.stdout.decode().strip().splitlines()
        if found.exit_code != 0 or len(site) != 1:
            raise RuntimeError(f"OpenHands venv site-packages not found: {found.stdout!r} {found.stderr!r}")
        await broker.put_file(env_id, f"{CENSUS_DIR}/sampler.py", CENSUS_SAMPLER.encode())
        await broker.put_file(env_id, f"{site[0]}/d153_census_hook.py", CENSUS_HOOK.encode())
        if self.http_capture:
            await broker.put_file(env_id, f"{CENSUS_DIR}/http_capture", b"1\n")
        await broker.put_file(env_id, f"{site[0]}/zz_d153_census.pth", b"import d153_census_hook\n")
        exec_id = None
        if self.census:
            exec_id = await broker.start_exec(env_id, [PY311, "-I", "-S", f"{CENSUS_DIR}/sampler.py", CENSUS_DIR],
                                              cwd="/", user="root")
        self.extra["census"] = {"site_packages": site[0], "sampler_exec": exec_id, "installed": time.time(),
                                "http_capture": self.http_capture}

    async def collect_census(self, sandbox) -> None:
        broker, env_id = sandbox._mgr.broker, sandbox.env_id
        await broker.run(env_id, ["/bin/sh", "-c", f"touch {CENSUS_DIR}/stop"], timeout_sec=30)
        if not self.census:
            await self._fetch_census_dir(sandbox)
            return
        await asyncio.sleep(1.5)
        sampler = await self._fetch_json(sandbox, f"{CENSUS_DIR}/sampler.json")
        env = {}
        for agent in (sampler or {}).get("run_agent", {}).values():
            env = dict(item.split("=", 1) for item in agent.get("environ", []) if "=" in item)
            break
        model = env.get("LLM_MODEL") or "openai/" + PINS["served_model"]
        base_url = env.get("LLM_BASE_URL") or ""
        t7 = {"model": model, "base_url": base_url}
        if self.litellm_map is not None and self.litellm_map.is_file():
            await sandbox.upload(self.litellm_map, f"{CENSUS_DIR}/litellm-map-at-T.json")
            await broker.put_file(env_id, f"{CENSUS_DIR}/t7.py", T7_SCRIPT.encode())
            login = [f"{k}={v}" for k, v in sandbox.login_env.items()]
            for mode in ("bundled", "remote"):
                argv = [self.backend.ENV_BIN, "-i", *login, VENV_PY, f"{CENSUS_DIR}/t7.py", mode,
                        f"{CENSUS_DIR}/litellm-map-at-T.json", model, base_url]
                outcome = await broker.run(env_id, argv, cwd="/", user="root", timeout_sec=180)
                t7[mode] = {"rc": outcome.exit_code, "stdout": outcome.stdout.decode(errors="replace")[-4000:],
                            "stderr_tail": outcome.stderr.decode(errors="replace")[-1500:]}
            t7["map_sha256"] = sha256_file(self.litellm_map)
        else:
            t7["error"] = "no litellm map at T on the rig (rigdata litellm-map-at-T.json)"
        self.extra["t7"] = t7
        await self._fetch_census_dir(sandbox)

    async def _fetch_census_dir(self, sandbox) -> None:
        spool = io.BytesIO()
        await sandbox._mgr.broker.fetch_tar(sandbox.env_id, CENSUS_DIR, spool)
        target = self.out / "census"
        target.mkdir(exist_ok=True)
        with tarfile.open(fileobj=io.BytesIO(spool.getvalue())) as archive:
            for member in archive.getmembers():
                if member.isfile() and not member.name.endswith(".py") and "litellm-map" not in member.name:
                    (target / Path(member.name).name).write_bytes(archive.extractfile(member).read())

    async def _fetch_json(self, sandbox, path: str):
        spool = io.BytesIO()
        try:
            await sandbox._mgr.broker.fetch_tar(sandbox.env_id, path, spool)
        except Exception:  # noqa: BLE001
            return None
        with tarfile.open(fileobj=io.BytesIO(spool.getvalue())) as archive:
            for member in archive.getmembers():
                if member.isfile():
                    return json.loads(archive.extractfile(member).read())
        return None

    # Fault hooks (c).
    def hook_gap(self, call: int) -> dict:
        channel = self.agent._relay
        self.loop.call_soon_threadsafe(channel.inject_gap, 1)
        return {"env_id": self.agent.env_id, "sid": channel.sid}

    def hook_kill_relayd(self, call: int) -> dict:
        sandbox = self.agent

        async def kill():
            outcome = await sandbox._mgr.broker.run(sandbox.env_id, [PY311, "-I", "-S", "-c", KILL_RELAYD],
                                                    cwd="/", user="root", timeout_sec=60)
            return {"rc": outcome.exit_code, "killed": outcome.stdout.decode(errors="replace").strip()}

        return asyncio.run_coroutine_threadsafe(kill(), self.loop).result(120)


# T8: the longest problem statement against the argv cap.


def t8_longest(observer: Observer, config: Path, out: Path) -> dict:
    """The agent command of the instance with the longest problem statement
    (chosen from the SWE tar), built from the live agent command of this
    trial: the instruction is rendered with NeMo Evaluator's own template
    code and shell quoted as Harbor quotes it, and the argv is counted as
    the backend counts it, with this sandbox's login environment."""
    import yaml
    from nemo_evaluator.environments.harbor import HarborEnvironment
    from nemo_evaluator.templates import render_template, resolve_template_path

    run = observer.agent_run
    if run is None:
        return {"error": "no agent command was seen"}
    backend = observer.backend
    words = shlex.split(run["command"])
    live = next((w[len("--instruction="):] for w in words if w.startswith("--instruction=")), None)
    if live is None or run["command"].count(shlex.quote(live)) != 1:
        return {"error": "the live instruction is not quoted exactly once in the agent command"}
    template = resolve_template_path((yaml.safe_load(config.read_text())["benchmarks"][0]).get("instruction_template"))
    split = json.loads((ASSETS / "splits.json").read_text())["datasets"]["full"]
    best = (-1, None)
    with tarfile.open(ASSETS / split["tar"]) as archive:
        for member in archive.getmembers():
            parts = member.name.split("/")
            # NeMo Evaluator's prompt (the template's problem statement) is
            # the task's instruction.md.
            if len(parts) == 2 and parts[1] == "instruction.md" and member.size > best[0]:
                best = (member.size, parts[0])

    def argv_of(command: str) -> list[str]:
        shell_cmd = backend.ecs_shell_command(command, run["cwd"], run["env"], run["user"])
        prefix = [backend.ENV_BIN, "-i", *[f"{k}={v}" for k, v in {**run["login"], **run["extra"]}.items()]]
        return prefix + [run["shell"], "-c", shell_cmd]

    async def render(task: str, tmp: Path) -> str:
        task_dir = stage_dataset("full", task, tmp)
        env = HarborEnvironment(task_dir.parent)
        seed = await env.seed(0)
        workdir = seed.sandbox_spec.workdir if seed.sandbox_spec else "/testbed"
        return render_template(template, original_prompt=seed.prompt, workspace_path=workdir, metadata=seed.metadata)

    with tempfile.TemporaryDirectory(prefix="d153-t8-") as tmp:
        live_task = observer.agent.task if observer.agent is not None else PINS["images"]["swe"]["instance"]
        rerendered = asyncio.run(render(live_task, Path(tmp) / "live"))
        longest = asyncio.run(render(best[1], Path(tmp) / "longest"))
    command = run["command"].replace(shlex.quote(live), shlex.quote(longest), 1)
    report = {}
    for name, text in (("live", run["command"]), ("longest", command)):
        argv = argv_of(text)
        size = backend.argv_bytes(argv)
        control = backend.control_bytes(argv)
        report[name] = {"argv_bytes": size, "control_bytes": control, "cap": backend.COMMAND_CAP,
                        "would_stage": size > backend.COMMAND_CAP
                        or control > backend.CONTROL_CAP - backend.CONTROL_MARGIN}
    report.update(longest_task=best[1], longest_instruction_md_bytes=best[0], template=str(template),
                  method_check_rerendered_equals_live=rerendered == live,
                  instruction_bytes={"live": len(live.encode()), "longest": len(longest.encode())})
    return report


# Collection.


def read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def summarize_upstream(rows: list[dict]) -> dict:
    posts = [r for r in rows if r.get("method") == "POST"]
    statuses: dict[str, int] = {}
    for row in posts:
        key = str(row["response"]["status"])
        statuses[key] = statuses.get(key, 0) + 1
    keys = [dict((k.lower(), v) for k, v in row["headers"]).get("x-request-id") for row in posts]
    dp_rank = sum(1 for row in posts if any(k.lower() == "x-data-parallel-rank" for k, _ in row["headers"]))
    reasoning = 0
    for row in posts:
        if row["response"]["status"] == 200:
            body = json.loads(base64.b64decode(row["response"]["body_b64"]))
            if body["choices"][0]["message"].get("reasoning"):
                reasoning += 1
    return {"requests": len(posts), "statuses": statuses, "request_ids": keys, "dp_rank_headers": dp_rank,
            "responses_with_reasoning": reasoning, "steps": [((r.get("note") or {}).get("step")) for r in posts],
            "body_sha256": [r["body_sha256"] for r in posts],
            "response_bytes": [len(base64.b64decode(r["response"]["body_b64"])) for r in posts],
            # The ledger tag's per session sequence number: the proxy's order
            # of the calls, also for answers the stub wrote late (a delay).
            "seq": [int(key.split(".")[1]) if key and key.count(".") == 2 else None for key in keys]}


def tool_outputs(rows: list[dict], marker: str) -> list[str]:
    """Tool message texts containing ``marker`` in the requests the stub got."""
    found = []
    for row in rows:
        if row.get("method") != "POST":
            continue
        body = json.loads(base64.b64decode(row["body_b64"]))
        for message in body.get("messages", []):
            if message.get("role") != "tool":
                continue
            content = message.get("content")
            text = content if isinstance(content, str) else "".join(
                part.get("text", "") for part in content or () if isinstance(part, dict))
            if marker in text and text not in found:
                found.append(text)
    return found


def nel_results(nel_out: Path) -> list[dict]:
    rows = []
    for path in sorted(nel_out.glob("*/results.jsonl")):
        for row in read_jsonl(path):
            details = row.get("scoring_details") or {}
            trajectory = row.get("trajectory") or []
            final = (trajectory[0].get("final_metrics") if trajectory and isinstance(trajectory[0], dict) else {}) or {}
            rows.append({
                "file": str(path.relative_to(nel_out)), "problem_idx": row.get("problem_idx"),
                "repeat": row.get("repeat"), "reward": row.get("reward"),
                "extracted_answer": row.get("extracted_answer"),
                "scoring": {k: details.get(k) for k in ("method", "test_exit_code", "reward_source", "reward_raw",
                                                        "d153", "error", "error_category")},
                "workspace_diff_preview": final.get("workspace_diff_preview"),
                "steps": len((trajectory[0] or {}).get("steps", [])) if trajectory and isinstance(trajectory[0], dict) else 0,
            })
    return rows


# T4: every outbound attempt in the agent sandbox, with its explanation.
# A host is explained when its failure under network none changes nothing
# the reference computed (each entry says why, and which check shows it).
EXPLAINED_HOSTS = {
    "raw.githubusercontent.com": "litellm's model cost map fetch at import (model_cost_map_url); offline it falls "
                                 "back to the bundled map, and T7 shows the served id's model info is the same "
                                 "under the bundled map and under the remote map at T",
}
# Sockets of the sandbox platform itself, not internet egress: E2B's
# in-sandbox orchestrator address (e2b-dev/infra
# packages/orchestrator/pkg/sandbox/network/pool.go, SANDBOX_ORCHESTRATOR_IP,
# default 192.0.2.1), which envd reaches over HTTP.
PLATFORM_ADDRESSES = {
    "192.0.2.1": "E2B's in-sandbox orchestrator address (SANDBOX_ORCHESTRATOR_IP), reached by envd; platform "
                 "traffic of every E2B sandbox, not an outbound attempt of the evaluated software",
}
LOOPBACK = re.compile(r"^(127\.|::1$|::ffff:127\.|localhost$|0\.0\.0\.0$)")


def _host_of(args: list[str], event: str) -> str | None:
    """The host of an audit event (its arguments are repr strings)."""
    if not args:
        return None
    first = args[0]
    if event in ("socket.getaddrinfo", "socket.gethostbyname", "socket.gethostbyaddr", "http.client.connect"):
        return first.strip("'\"b")
    match = re.match(r"^\(\s*'([^']+)'", first)
    return match.group(1) if match else first


def census_summary(census: Path) -> dict:
    """T4 and the run_agent.py side of T5 from the census files."""
    sampler = json.loads((census / "sampler.json").read_text()) if (census / "sampler.json").exists() else None
    processes, attempts = [], []
    for path in sorted(census.glob("py-*.jsonl")):
        rows = read_jsonl(path)
        cmdline = next((r.get("cmdline", "") for r in rows if r.get("event") == "start"), "")
        processes.append(cmdline[:200])
        for row in rows:
            if row.get("event") == "start":
                continue
            host = _host_of(row.get("args") or [], row["event"])
            if host is None or LOOPBACK.match(host):
                continue
            attempts.append({"process": cmdline[:120], "event": row["event"], "host": host,
                             "args": (row.get("args") or [])[:2]})
    remote = []
    for key, entry in ((sampler or {}).get("remote") or {}).items():
        remote.append({"socket": key, "states": entry.get("states"), "inbound": entry.get("inbound"),
                       "owner": entry.get("owner"), "remote_port": entry.get("remote_port")})
    hosts = sorted({a["host"] for a in attempts})
    outbound = [r for r in remote if not r["inbound"]]
    unexplained = [h for h in hosts if h not in EXPLAINED_HOSTS]
    def remote_ip(entry: dict) -> str:
        return entry["socket"].rsplit(" -> ", 1)[-1].rsplit(":", 1)[0].removeprefix("::ffff:")

    dns = [r for r in outbound if r["remote_port"] == 53]
    platform = [r for r in outbound if r["remote_port"] != 53 and remote_ip(r) in PLATFORM_ADDRESSES]
    other = [r for r in outbound if r["remote_port"] != 53 and remote_ip(r) not in PLATFORM_ADDRESSES]
    agents = {}
    for pid, agent in ((sampler or {}).get("run_agent") or {}).items():
        env = dict(item.split("=", 1) for item in agent.get("environ", []) if "=" in item)
        agents[pid] = {"argv0": agent.get("argv0"), "PATH": env.get("PATH"), "keys": sorted(env),
                       "LLM_MODEL": env.get("LLM_MODEL"), "LLM_BASE_URL": env.get("LLM_BASE_URL")}
    return {"sampler_samples": (sampler or {}).get("samples"), "sampler_stopped": (sampler or {}).get("stopped"),
            "processes_with_hook": processes,
            "hook_in_run_agent": any("/installed-agent/run_agent.py" in p for p in processes),
            "attempts": attempts[:100], "hosts": hosts, "explained": {h: EXPLAINED_HOSTS.get(h) for h in hosts},
            "unexplained_hosts": unexplained, "dns_sockets": dns, "other_outbound_sockets": other,
            "platform_sockets": platform,
            "platform_explained": {ip: PLATFORM_ADDRESSES[ip] for ip in sorted({remote_ip(r) for r in platform})},
            "inbound_sockets": [r for r in remote if r["inbound"]], "run_agent": agents}


def grep_log(path: Path, patterns: dict[str, str]) -> dict[str, list[str]]:
    found = {name: [] for name in patterns}
    if not path.exists():
        return found
    for line in path.read_text(errors="replace").splitlines():
        for name, pattern in patterns.items():
            if re.search(pattern, line) and len(found[name]) < 20:
                found[name].append(line[-400:])
    return found


LOG_PATTERNS = {
    "shim": r"openhands-sdk HACK",
    "runner_patch": r"Runner patch:|LLM timeout patch:|Reasoning\+metrics patch:|Cmd timeout patch",
    "timed_out": r"agent\.run\(\) timed out",
    "response_grace": r"in-flight model response persistence",
    "flushed": r"timed-out agent flushed after SIGTERM",
    "timeout_verify": r"timed out after .* produced workspace changes|submitting for verification",
    "crash_verify": r"agent crashed with workspace changes",
    "agent_raised": r"agent\.run\(\) raised",
    "proxy_ready": r"Adapter proxy ready",
    "infra": r"infra failure|InfraError",
    "timeout_resolved": r"timeout resolved",
}


# Run.


def build_script(kind_script: str, task_dir: Path, observer_hooks: dict) -> scenario_scripts.HookedScript:
    patch_b64 = (base64.b64encode(gold_patch(task_dir).encode()).decode()
                 if kind_script in ("a", "a-t6", "c") else "")
    data = {
        "a": lambda: scenario_scripts.scenario_a(patch_b64),
        "a-t6": lambda: scenario_scripts.scenario_a_t6(patch_b64),
        "c": lambda: scenario_scripts.scenario_c(patch_b64),
        "fixture-openhands": stub_scripts.openhands_script,
        "fixture-terminus": stub_scripts.terminus_script,
    }[kind_script]()
    return scenario_scripts.HookedScript(data, hooks=observer_hooks)


def run_trial(kind: str, out: Path) -> int:
    spec = KINDS[kind]
    out.mkdir(parents=True, exist_ok=True)
    site = load_site()
    dirs = rigdata.rig_dirs(site)
    task = PINS["images"]["swe"]["instance"] if spec["benchmark"] == "swe" else PINS["images"]["tb"]["task"]
    report: dict = {"kind": kind, "task": task, "benchmark": spec["benchmark"], "dataset": spec["dataset"],
                    "started": stamp(), "rig_differences": RIG_DIFFERENCES + KIND_DIFFERENCES.get(kind, [])}
    datasets = out / "harbor_datasets"
    task_dir = stage_dataset(spec["dataset"], task, datasets)
    records = out / "records"
    records.mkdir(parents=True, exist_ok=True)
    cfg = backend_config(spec["benchmark"], records, dirs)
    cfg_path = write_json(out / "backend-config.json", cfg)
    ledger = out / "ledger.jsonl"
    overrides = rig_overrides(spec["dataset"], task, out / "harbor_overrides")
    env = shard_environment(out, datasets, cfg_path, records, ledger, dirs, overrides)
    os.environ.clear()
    os.environ.update(env)
    report["shard_env_keys"] = sorted(env)

    formatter = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    for handler in (logging.FileHandler(out / "nel.log"), logging.StreamHandler(sys.stderr)):
        handler.setFormatter(formatter)
        logging.getLogger().addHandler(handler)
    logging.getLogger().setLevel(logging.INFO)

    entry = load_entry()
    package = entry.load_package()
    register = importlib.import_module(f"{package}.register")
    install = register.install(entry.PINS)
    report["hooks"] = {"pins_sha256": install["pins_sha256"], "hooks": install.get("hooks"),
                       "nel_files": install["nel"]["files"], "harbor_files": install["harbor"]["files"],
                       "gym_files": install["gym"]["files"]}
    configgen = importlib.import_module(f"{package}.configgen")
    config = configgen.make_config(spec["benchmark"], spec["dataset"], 1, 0, out / "nel")
    report["config"] = {"path": str(config), "provenance": entry.check_config(config, install["pins_sha256"]),
                        "sha256": sha256_file(config)}

    observer = Observer(out, kind, package, census=spec.get("census", False),
                        http_capture=spec.get("http_capture", False),
                        stream_probe=spec.get("stream_probe", False), litellm_map=dirs["litellm_map"])
    observer.task = task
    script = build_script(spec["script"], task_dir, {"gap": observer.hook_gap,
                                                      "kill_relayd": observer.hook_kill_relayd})
    port = STUB_PORT if port_free(STUB_PORT) else 0
    stub = stub_model.make_server(port=port, record=str(out / "upstream.jsonl"), model=PINS["served_model"],
                                  seed=spec["seed"])
    stub.script = script
    threading.Thread(target=stub.serve_forever, name="stub-model", daemon=True).start()
    overrides = list(spec.get("overrides", ()))
    if stub.server_address[1] != STUB_PORT:
        overrides.insert(0, f"services.nemotron.url=http://127.0.0.1:{stub.server_address[1]}/v1/chat/completions")
    report["stub"] = {"port": stub.server_address[1], "seed": spec["seed"], "script": spec["script"]}
    report["overrides"] = overrides
    observer.install()

    started = time.monotonic()
    os.chdir(entry.GYM)
    from nemo_evaluator.cli.main import cli

    args = ["eval", "run", str(config)] + [item for override in overrides for item in ("-O", override)]
    try:
        code = cli.main(args=args, prog_name="nel", standalone_mode=False)
        status = {"exit": 0 if code in (None, 0) else code}
    except SystemExit as exit_:
        status = {"exit": exit_.code}
    except Exception as error:  # noqa: BLE001 (the report says what failed)
        status = {"exit": 1, "error": f"{type(error).__name__}: {error}"[:2000]}
    status["seconds"] = round(time.monotonic() - started, 1)
    report["nel"] = status
    log(f"trial {kind}: NeMo Evaluator exit {status.get('exit')} after {status['seconds']} s")

    upstream = read_jsonl(out / "upstream.jsonl")
    report["upstream"] = summarize_upstream(upstream)
    report["stub_log"] = list(script.log)
    report["hooks_fired"] = list(script.fired)
    report["results"] = nel_results(out / "nel")
    report["attempts"] = read_jsonl(records / "attempts.jsonl")
    report["sandbox_events"] = read_jsonl(records / "sandboxes.jsonl")
    report["faults"] = read_jsonl(records / "faults.jsonl")
    report["backend_summaries"] = [json.loads(p.read_text()) for p in sorted(records.glob("backend-*.json"))]
    report["mirror_census"] = len(read_jsonl(records / "mirror-census.jsonl"))
    report["ledger"] = read_jsonl(ledger)
    report["observer"] = {"sandboxes": observer.sandboxes, "proxy_port": observer.proxy.get("port"),
                          "proxy_interceptors": [i.get("name") if isinstance(i, dict) else i for i in
                                                 (observer.proxy.get("kwargs") or {}).get("interceptor_specs") or []],
                          "proxy_upstream": (observer.proxy.get("kwargs") or {}).get("upstream_url"),
                          "patch_outputs": observer.patch_outputs, "shim_outputs": observer.shim_outputs,
                          "captured_diffs_sha256": [sha256_bytes(d.encode()) for d in observer.captured_diffs],
                          **observer.extra}
    report["proxy_kwargs_keys"] = sorted((observer.proxy.get("kwargs") or {}))
    report["gold_patch_sha256"] = sha256_bytes(gold_patch(task_dir).encode()) if spec["benchmark"] == "swe" else None
    report["captured_diff_equals_gold"] = (
        [diff_body(d) == diff_body(gold_patch(task_dir)) for d in observer.captured_diffs]
        if spec["benchmark"] == "swe" else None)
    report["log"] = grep_log(out / "nel.log", LOG_PATTERNS)
    report["t5_bash"] = tool_outputs(upstream, "D153_T5_PATH=") if kind == "a-main" else None
    execs = read_jsonl(out / "execs.jsonl")
    paths: dict[str, int] = {}
    for row in read_jsonl(out / "relay-http.jsonl"):
        key = f"{row['method']} {row['target']}".replace(f"/s/{row['sid']}/", "/s/<own>/")
        paths[key] = paths.get(key, 0) + 1
    report["relay_paths"] = paths
    report["execs"] = {
        "count": len(execs), "staged": sum(e.get("staged") or 0 for e in execs),
        "argv_bytes_max": max((e.get("argv_bytes") or 0 for e in execs), default=0),
        "with_stderr": sum(1 for e in execs if e.get("err_bytes")),
        "capture_bytes_per_episode": [e.get("out_bytes") for e in execs if e.get("capture")],
        "h4": [(e["phase"], e.get("rc")) for e in execs if e.get("h4")],
        "order_verify": [("h4" if e.get("h4") else "test_sh") for e in execs if e.get("h4") or e.get("test_sh")],
        "install_check_rc": [e.get("rc") for e in execs
                             if e.get("cmd_head", "").startswith("[ -f /opt/openhands-sdk-venv/bin/python ]")],
        "sdk_installs": sum(1 for e in execs if "pip install openhands-sdk" in e.get("cmd_head", "")),
        "verify_test_rc": [e.get("rc") for e in execs if e.get("test_sh")],
    }
    if kind == "c":
        report["c_markers"] = {m: bool(tool_outputs(upstream, m)) for m in ("before-gap", "after-gap", "after-oversized",
                                                                              "lost-answer")}
    if kind == "a-t3":
        import t3

        try:
            agent_sid = next((s["sid"] for s in observer.sandboxes if s["phase"] == "agent"), None)
            report["t3"] = t3.t3_report(HERE / "fixtures", out, agent_sid)
        except Exception as error:  # noqa: BLE001
            report["t3"] = {"equal": False, "error": f"{type(error).__name__}: {error}"[:1000]}
    if kind == "a-main":
        report["t4"] = census_summary(out / "census")
    if kind == "a-main":
        try:
            report["t8"] = t8_longest(observer, config, out)
        except Exception as error:  # noqa: BLE001
            report["t8"] = {"error": f"{type(error).__name__}: {error}"[:1000]}
    report["finished"] = stamp()
    write_json(out / "trial.json", report)
    stub.shutdown()
    return 0 if status.get("exit") == 0 else 1


HUNK = re.compile(r"^(@@ -[0-9,]+ \+[0-9,]+ @@).*$")


def diff_body(text: str) -> list[str]:
    """A unified diff without its ``index`` lines, the function context
    after each hunk range (git's heuristics differ from the generator of the
    dataset's patch) and trailing blank lines: what remains is the change."""
    return [HUNK.sub(r"\1", line) for line in text.rstrip("\n").splitlines() if not line.startswith("index ")]


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("kind", choices=sorted(KINDS))
    parser.add_argument("--out", required=True)
    args = parser.parse_args(argv)
    return run_trial(args.kind, Path(args.out).resolve())


if __name__ == "__main__":
    with contextlib.suppress(KeyboardInterrupt):
        sys.exit(main())
