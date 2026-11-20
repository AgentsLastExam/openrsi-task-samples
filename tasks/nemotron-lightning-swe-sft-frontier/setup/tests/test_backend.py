"""WP2: the d153 sandbox backend (``environment/tools/d153nel/{backend,broker,pins}.py``).

Offline tests run against an in process fake of the public sandbox client
(``FakeClient``, the method names and error codes of RSI-Harness 6ff60ae
``rsi_sandbox_client.SandboxClient``) and need NeMo Evaluator 230c8411 in the
running Python for everything that touches ``backend.py`` (the backend is a
NEL ``SandboxManager``); without it those tests skip. The pins and broker
wrapper tests need only the standard library.

Live tests (``-k live``) run on the M1 rig against the real harness broker
with its E2B runtime; they skip unless ``D153_WP2_LIVE=1`` and the broker
endpoint (``RSI_SANDBOX_SOCKET``, ``RSI_SANDBOX_TOKEN``,
``RSI_SANDBOX_PYTHONPATH``) are set:

* a stateless SWE-bench Verified lifecycle through NEL's own
  ``StatelessSandbox`` (agent sandbox ``none``, verify sandbox ``none``),
  with the workspace moved by NEL's ``SandboxExecTransfer``;
* a stateful Terminal-Bench 2.1 lifecycle through NEL's ``StatefulSandbox``
  with NEL's oracle solver and NEL's verifier (oracle 1, nop 0).
"""

from __future__ import annotations

import asyncio
import base64
import builtins
import hashlib
import io
import json
import os
import signal
import subprocess
import sys
import tarfile
import threading
import time
import uuid
from collections import defaultdict
from pathlib import Path

import pytest

TASK_ROOT = Path(__file__).resolve().parents[2]
TOOLS = TASK_ROOT / "environment" / "tools"
sys.path.insert(0, str(TOOLS))

from d153nel import broker as brokermod  # noqa: E402
from d153nel import pins as pinsmod  # noqa: E402

IMAGES = TASK_ROOT / "tests" / "assets" / "images.json"
ALLOWED = TASK_ROOT / "tests" / "assets" / "network-grade-allowed.json"
NETWORK_GRADE = TASK_ROOT / "tests" / "assets" / "network-grade.json"
MINI_TAR = TASK_ROOT / "environment" / "swebench" / "mini.tar"
TB_TAR = TASK_ROOT / "tests" / "assets" / "harbor" / "terminal-bench-2-1.tar"
OWNED = ("backend.py", "broker.py", "pins.py")
SWE_TASK = "django__django-12050"
TB_TASK = "regex-log"
PY311 = "/opt/miniconda3/bin/python3.11"


def _nel():
    return pytest.importorskip("nemo_evaluator.sandbox.manager", reason="needs NeMo Evaluator 230c8411")


def _backend():
    _nel()
    from d153nel import backend

    return backend


# Byte copies and wording.


# The Judge lines the Work copy replaces (decision 38): only the interpreter of relayd, pymirrord and the
# readiness probes (the sandbox's own) and the layers document passed to the layer setup. Everything else of the
# Judge copy is in the Work copy unchanged; Work's additions only add lines.
REPLACED_JUDGE_LINES = {
    "def argv(self, port: int, sid: str) -> list[str]:",
    'return [PY311, "-I", "-S", f"{D153_DIR}/relayd.py", "run", "--port", str(port), "--sid", sid,',
    "async def open(self, broker: AsyncBroker, env_id: str, proxy_url: str, sid: str, port: int, *, on_fault=None):",
    "return await _call_with_optional(launch, broker, env_id, proxy_url, sid, on_fault=on_fault)",
    'exec_id = await broker.start_exec(env_id, self.argv(port, sid), service=SERVICE, cwd="/", user="root")',
    "return _call_with_optional(self.channel_cls, broker, env_id, exec_id, proxy_url, sid, on_fault=on_fault)",
    "cwd=self._cwd)",
    'self.env_id, [PY311, "-I", "-S", f"{D153_DIR}/pymirrord.py", "--root", MIRROR_ROOT, "--port", str(port)],',
    'ready = await self._raw([PY311, "-I", "-S", "-c", _ready_probe(port, "/simple/")], timeout=90)',
    'self._background[name] = await broker.start_exec(self.env_id, [str(a) for a in item["argv"]],',
    'service=SERVICE, cwd="/", user="root")',
    'ready = await self._raw([PY311, "-I", "-S", "-c", _ready_probe(int(item["port"]), item["ready_path"])],',
    "channel = await mgr.relay.open(mgr.broker, self.env_id, proxy_url, sid, parsed.port, on_fault=on_fault)",
}


def test_judge_copies_are_byte_equal():
    """broker.py and pins.py are byte copies. backend.py is the Judge's plus Work's additions (decision 38): it
    names the Judge copy it extends, and of the Judge's lines it replaces only REPLACED_JUDGE_LINES."""
    import difflib

    for name in OWNED:
        original = (TOOLS / "d153nel" / name).read_bytes()
        copy = (TASK_ROOT / "tests" / "d153nel" / name).read_bytes()
        if name == "backend.py":
            assert f'JUDGE_BACKEND_SHA256 = "{hashlib.sha256(copy).hexdigest()}"'.encode() in original
            removed = [line[1:].strip() for line in difflib.unified_diff(
                copy.decode().splitlines(), original.decode().splitlines(), lineterm="", n=0)
                if line.startswith("-") and not line.startswith("---")]
            assert set(removed) == REPLACED_JUDGE_LINES and len(removed) == len(REPLACED_JUDGE_LINES)
            continue
        assert hashlib.sha256(original).hexdigest() == hashlib.sha256(copy).hexdigest(), name


# sha256 of site and wording deny list tokens (the words themselves stay out
# of the repository): cluster, account, partition, user, storage names and
# the forbidden wording.
DENY_DIGESTS = frozenset({
    "3d9382043659eb78db964fed2eeedfd5f205ebc6bef200c0b7e6f8d50eb4e539",
    "4848b001e417e7514a51465ecf92ee8631ccbb31ba5e8ba413ff5b3f6ca9ceac",
    "5d6478e5eb918cf49baa12b6075c71f06e46079c37bc732ce53b68a5c4669f1d",
    "6b2bfb4f35c729bd931e52f20b38c242b6b1272dfe2b066746e22c10920b7311",
    "6c62f6c72eafe2784000c3901323dd16391e6bb5d6f773716fd37b2ca09a2a96",
    "9877f886f03e5e1c520003c8fbf3ce3e81cf2dd1dc4548c96cc475614cb3f87c",
    "a4908f68eb8a600975e42049c9cc09c413e26cad48227e8ebf0307c25cf1eba0",
    "e5cf0501b07c16bb0e88df36c2f1b34316002449b838f60957b252cf6207a3f9",
})


def test_owned_files_have_no_dash_punctuation_or_site_names():
    import re

    for name in [*(f"environment/tools/d153nel/{n}" for n in OWNED), "setup/tests/test_backend.py"]:
        text = (TASK_ROOT / name).read_text()
        assert "\u2014" not in text and "\u2013" not in text, name
        tokens = set(re.findall(r"[a-z0-9][a-z0-9-]*", text.lower()))
        tokens |= {part for token in tokens for part in token.split("-")}
        hits = {hashlib.sha256(token.encode()).hexdigest() for token in tokens} & DENY_DIGESTS
        assert not hits, (name, sorted(hits))


# Pins (standard library only).


DERIVED_TASKS = ["qemu-alpine-ssh", "qemu-startup"]


def unpinned_derived(tmp_path):
    """images.json with the two derived pins nulled, as before their images were pushed."""
    data = json.loads(IMAGES.read_text())
    for task in DERIVED_TASKS:
        data[task].update(ref=None, index_digest=None, amd64_digest=None, template=None)
    path = tmp_path / "images-unpinned.json"
    path.write_text(json.dumps(data))
    return path


def test_pins_load_the_benchmark_table(tmp_path):
    table = pinsmod.PinTable.load(IMAGES)
    assert len(table) == 589
    assert table.counts() == {"swe": 500, "tb": 87, "derived": 2}
    # The derived qemu images are pinned (2026-10-05); a table without them reports both pending.
    assert table.pending() == []
    assert all(table.get(task).ref and not table.get(task).pending for task in DERIVED_TASKS)
    assert pinsmod.PinTable.load(unpinned_derived(tmp_path)).pending() == DERIVED_TASKS
    for pin in (table.get(SWE_TASK), table.get(TB_TASK)):
        assert pin.ref.startswith("mirror.gcr.io/") and pin.ref.endswith("@" + pin.index_digest)


def test_pins_resolve_every_nel_naming():
    table = pinsmod.PinTable.load(IMAGES)
    built = f"nel-harbor/swebench-verified-mini@1.0/{SWE_TASK}:0123456789ab"
    assert table.for_spec(built).task == SWE_TASK
    assert table.for_spec("x", {"HARBOR_TASK_DIR": f"/tmp/ds/{SWE_TASK}"}).task == SWE_TASK
    assert table.for_spec(built, {}, f"/tmp/ds/{SWE_TASK}/environment").task == SWE_TASK
    tb = table.for_spec("alexgshaw/regex-log:20251031")
    assert tb.task == TB_TASK and tb.kind == "tb" and tb.workdir == "/app"
    swe = table.get(SWE_TASK)
    assert swe.workdir == "/testbed/" and swe.env_dict()["PATH"].startswith("/opt/miniconda3/bin")
    with pytest.raises(pinsmod.PinError):
        table.for_spec("alexgshaw/regex-log:20251031", {"HARBOR_TASK_DIR": f"/tmp/{SWE_TASK}"})
    with pytest.raises(pinsmod.PinError):
        table.for_spec("unknown/image:latest")


def test_pins_refuse_malformed_tables():
    good = json.loads(IMAGES.read_text())[SWE_TASK]
    for broken in (
        {**good, "kind": "other"},
        {**good, "ref": None},
        {**good, "ref": good["ref"].replace("@sha256", ":latest@md5")},
        {**good, "index_digest": "sha256:" + "0" * 64},
        {**good, "env": ["NOEQUALS"]},
        {**good, "workdir": "relative"},
        {k: v for k, v in good.items() if k != "source_tag"},
    ):
        with pytest.raises(pinsmod.PinError):
            pinsmod.PinTable.from_mapping({SWE_TASK: broken})
    derived = json.loads(IMAGES.read_text())["qemu-startup"]
    with pytest.raises(pinsmod.PinError):
        pinsmod.PinTable.from_mapping({"q": {**derived, "index_digest": "sha256:" + "1" * 64}})


# The fake broker client.


class FakeError(Exception):
    def __init__(self, code, field="x", message=None):
        super().__init__(message or f"fake {code}")
        self.code = code
        self.field = field


ENV_PART = (b"PATH=/root/.local/bin:/opt/miniconda3/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin\0"
            b"HOME=/root\0TZ=Etc/UTC\0PWD=/testbed\0_=/usr/bin/cat\0SHLVL=0\0"
            b"SHELL=/bin/bash\0PS1=\\w $ \0")  # the last two: E2B's provisioning profile files


def default_handler(fake, env_id, argv, cwd, env, user, timeout):
    if argv[:3] == [PY311, "-I", "-S"] and "-c" in argv:
        return "exited", 0, b"3.11\n", b""
    if argv and "/proc/self/environ" in argv[-1]:
        return "exited", 0, b"profile noise\n\x01D153B\x01/usr/bin/bash\x01D153S\x01" + ENV_PART, b""
    if argv and argv[-1].startswith("IFS=:;"):
        return "exited", 0, b"/usr/bin/bash", b""
    return "exited", 0, b"", b""


def _utf8(text):
    try:
        text.encode()
    except UnicodeEncodeError:
        return False
    return True


class FakeClient:
    """In process stand in for ``rsi_sandbox_client.SandboxClient``."""

    def __init__(self, handler=default_handler):
        self.handler = handler
        self.calls = []
        self.inject = defaultdict(list)
        self.lock = threading.Lock()
        self.envs = {}
        self.handles = {}
        self.released = []
        self.pulls = []
        self.jobs = {}
        self.execs = {}
        self.exec_by_request = {}
        self.stages = {}
        self.files = {}
        self.build_log = ""

    def _enter(self, name, *args, **kwargs):
        with self.lock:
            self.calls.append((name, args, kwargs))
            if self.inject[name]:
                raise self.inject[name].pop(0)

    def names(self):
        return [c[0] for c in self.calls]

    # environments
    def env_create(self, spec, request_id=None):
        self._enter("env_create", spec, request_id=request_id)
        env_id = "e" + uuid.uuid4().hex
        self.envs[env_id] = {"spec": spec, "state": "created", "handle": spec["services"]["main"]["image"]}
        return {"env_id": env_id}

    def env_start(self, env_id, wait_timeout_sec, request_id=None):
        self._enter("env_start", env_id, wait_timeout_sec, request_id=request_id)
        self.envs[env_id]["state"] = "ready"
        return {"state": "ready"}

    def wait_env(self, env_id, timeout_sec):
        self._enter("wait_env", env_id, timeout_sec)
        return {"state": self.envs[env_id]["state"]}

    def env_destroy(self, env_id):
        self._enter("env_destroy", env_id)
        self.envs[env_id]["state"] = "removed"
        return {"state": "removed"}

    def env_list(self):
        return {"envs": [{"env_id": k, "state": v["state"]} for k, v in self.envs.items() if v["state"] != "removed"]}

    # images
    def image_pull(self, ref, policy="missing", request_id=None):
        self._enter("image_pull", ref, policy, request_id=request_id)
        job = "j" + uuid.uuid4().hex
        handle = "i" + uuid.uuid4().hex
        self.pulls.append(ref)
        self.handles[handle] = ref
        self.jobs[job] = handle
        return job

    def job_wait(self, job_id, log_offset=0, wait_sec=25):
        self._enter("job_wait", job_id, log_offset, wait_sec)
        log = self.build_log if log_offset == 0 else ""
        return {"state": "succeeded", "log": log, "next_offset": log_offset + len(log),
                "result": {"image": {"handle": self.jobs[job_id]}}}

    def image_release(self, image):
        self._enter("image_release", image)
        if any(e["handle"] == image and e["state"] != "removed" for e in self.envs.values()):
            raise FakeError("busy", "image", "a live env of this session uses it")
        self.handles.pop(image)
        self.released.append(image)
        return {"released": image}

    # execs
    def exec_start(self, env_id, service, argv, *, cwd=None, env=None, user=None, timeout_sec=None,
                   merge_stderr=False, request_id=None):
        self._enter("exec_start", env_id, service, argv, cwd=cwd, env=env, user=user, timeout_sec=timeout_sec,
                    merge_stderr=merge_stderr, request_id=request_id)
        body = json.dumps({"env_id": env_id, "service": service, "argv": list(argv), "cwd": cwd, "env": env or {},
                           "user": user, "timeout_sec": timeout_sec, "merge_stderr": merge_stderr,
                           "request_id": request_id}, separators=(",", ":"))
        if len(body) > 128 * 1024:  # the client's MAX_CONTROL_BYTES
            raise FakeError("quota", "bundle", "control request exceeds limit")
        if any("\0" in a for a in argv) or not all(_utf8(a) for a in argv):  # the broker's Text and encode()
            raise FakeError("invalid", "argv", "argv is not NUL free UTF-8")
        if request_id in self.exec_by_request:
            return self.exec_by_request[request_id]
        if sum(len(a.encode()) for a in argv) + sum(len(k) + len(v) for k, v in (env or {}).items()) > 65536:
            raise FakeError("quota", "argv", "argv and env exceed 64 KiB")
        assert self.envs[env_id]["state"] == "ready"
        exec_id = "x" + uuid.uuid4().hex
        state, code, out, err = self.handler(self, env_id, list(argv), cwd, env, user, timeout_sec)[:4]
        reason = {"timed_out": "timeout"}.get(state)
        self.execs[exec_id] = {"state": state, "exit_code": code, "stdout": out, "stderr": err, "reason": reason,
                               "argv": list(argv), "cwd": cwd, "env": env, "user": user, "timeout": timeout_sec,
                               "merge_stderr": merge_stderr, "env_id": env_id}
        self.exec_by_request[request_id] = exec_id
        return exec_id

    def exec_wait(self, exec_id, stdout_offset=0, stderr_offset=0, wait_sec=25, max_bytes=1 << 20):
        self._enter("exec_wait", exec_id, stdout_offset, stderr_offset, wait_sec, max_bytes)
        e = self.execs[exec_id]
        out, err = e["stdout"][stdout_offset:], e["stderr"][stderr_offset:]
        return {"state": e["state"], "exit_code": e["exit_code"], "reason": e["reason"],
                "stdout_b64": base64.b64encode(out).decode(), "stderr_b64": base64.b64encode(err).decode(),
                "stdout_offset": len(e["stdout"]), "stderr_offset": len(e["stderr"]),
                "stdout_total": len(e["stdout"]), "stderr_total": len(e["stderr"])}

    def exec_kill(self, exec_id, signal="TERM", scope="group"):
        self._enter("exec_kill", exec_id, signal, scope)
        return {}

    # files
    def stage_put(self, data, *, stage_id=None, offset=0, final=True, sha256=None, request_id=None):
        self._enter("stage_put", len(data), stage_id=stage_id, offset=offset, final=final, request_id=request_id)
        stage_id = stage_id or "s" + uuid.uuid4().hex
        buffer = self.stages.setdefault(stage_id, bytearray())
        assert len(buffer) == offset
        buffer.extend(data)
        if final:
            assert hashlib.sha256(bytes(buffer)).hexdigest() == sha256
        return {"stage_id": stage_id}

    def copy_in(self, env_id, service, dest_dir, stage_id, request_id=None):
        self._enter("copy_in", env_id, service, dest_dir, stage_id, request_id=request_id)
        with tarfile.open(fileobj=io.BytesIO(bytes(self.stages.pop(stage_id))), mode="r:") as archive:
            for member in archive.getmembers():
                if member.isfile():
                    path = dest_dir.rstrip("/") + "/" + member.name.lstrip("./")
                    self.files[(env_id, path)] = (archive.extractfile(member).read(), member.mode)
        return {"entries": 1}

    def copy_out(self, env_id, service, path, max_bytes, exclude=()):
        self._enter("copy_out", env_id, service, path, max_bytes)
        if (env_id, path) not in self.files:
            raise FakeError("invalid", "path", f"{path} does not exist")
        data = self.files[(env_id, path)][0]
        stage_id = "s" + uuid.uuid4().hex
        self.stages[stage_id] = bytearray(brokermod.tar_single_file("./" + path.rsplit("/", 1)[-1], data))
        return {"stage_id": stage_id, "bytes": len(data), "entries": 1, "skipped": 0}

    def stage_get(self, stage_id, offset=0, length=16 << 20):
        self._enter("stage_get", stage_id, offset, length)
        return bytes(self.stages[stage_id][offset:offset + length])


async def _no_sleep(_seconds):
    await asyncio.sleep(0)


def make_broker(fake):
    return brokermod.AsyncBroker(fake, threads=8, sleep=_no_sleep)


def swe_spec(phase="agent", task=SWE_TASK):
    from nemo_evaluator.sandbox.base import SandboxSpec

    env = {"HARBOR_TASK_DIR": f"/tmp/ds/{task}"} if phase == "agent" else {}
    return SandboxSpec(image=f"nel-harbor/swebench-verified-mini@1.0/{task}:0123456789ab", workdir="/testbed",
                       env=env, environment_dir=f"/tmp/ds/{task}/environment")


def tb_spec(task=TB_TASK, tag="alexgshaw/regex-log:20251031"):
    from nemo_evaluator.sandbox.base import SandboxSpec

    return SandboxSpec(image=tag, workdir="/app", env={"HARBOR_TASK_DIR": f"/tmp/ds/{task}"},
                       environment_dir=f"/tmp/ds/{task}/environment")


def cfg(tmp_path, **overrides):
    base = {"benchmark": "swe", "relay": False, "agent_network": "none", "verify_network_default": "none",
            "pins_path": str(IMAGES), "records_dir": str(tmp_path / "records"), "mode": "smoke",
            "handle_linger_sec": 0, "network_allowed_path": str(ALLOWED)}
    base.update(overrides)
    return base


@pytest.fixture
def restore_signals():
    saved = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT)}
    yield
    for s, handler in saved.items():
        signal.signal(s, handler)


def make_manager(tmp_path, fake=None, concurrency=4, **overrides):
    backend = _backend()
    fake = fake or FakeClient()
    layers = overrides.pop("layers", backend.NoLayers())
    mirror = overrides.pop("mirror", backend.NoMirror())
    relay = overrides.pop("relay_provider", None)
    config = cfg(tmp_path, **overrides)
    if config["benchmark"] == "tb":
        config.pop("network_allowed_path")
    mgr = backend.RsiSandboxManager(concurrency, config, broker=make_broker(fake), layers=layers, mirror=mirror,
                                    relay=relay)
    return mgr, fake


def run(coro):
    return asyncio.run(coro)


def records(tmp_path, name):
    path = tmp_path / "records" / name
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


# Broker wrapper (standard library only).


def test_busy_on_exec_start_is_replayed_with_the_same_request_id():
    fake = FakeClient()
    fake.envs["e1"] = {"state": "ready", "handle": "i1", "spec": {}}
    fake.inject["exec_start"] = [FakeError("busy", "requests"), FakeError("busy", "requests")]
    broker = make_broker(fake)
    outcome = run(broker.run("e1", ["true"]))
    starts = [c for c in fake.calls if c[0] == "exec_start"]
    assert len(starts) == 3 and len({c[2]["request_id"] for c in starts}) == 1
    assert len(fake.execs) == 1 and outcome.state == "exited"
    assert broker.counters["busy_retries"] == 2


def test_unknown_outcome_is_replayed_with_the_same_request_id():
    fake = FakeClient()
    fake.envs["e1"] = {"state": "ready", "handle": "i1", "spec": {}}
    fake.inject["exec_start"] = [FakeError("unknown-outcome", "transport")]
    broker = make_broker(fake)
    run(broker.run("e1", ["true"]))
    starts = [c for c in fake.calls if c[0] == "exec_start"]
    assert len(starts) == 2 and starts[0][2]["request_id"] == starts[1][2]["request_id"]


def test_quota_waits_only_when_asked_and_only_for_live_counts():
    fake = FakeClient()
    broker = make_broker(fake)
    fake.inject["image_pull"] = [FakeError("quota", "max_jobs_running")] * 2
    result = run(broker.pull("mirror.gcr.io/a/b@sha256:" + "0" * 64))
    pulls = [c for c in fake.calls if c[0] == "image_pull"]
    assert len(pulls) == 3 and len({c[2]["request_id"] for c in pulls}) == 3  # a refused pull made nothing
    assert result.handle.startswith("i") and broker.counters["quota_waits"] == 2
    fake.inject["image_pull"] = [FakeError("quota", "max_operations")]
    with pytest.raises(brokermod.BrokerError) as info:
        run(broker.pull("mirror.gcr.io/a/b@sha256:" + "0" * 64))
    assert info.value.field == "max_operations"
    fake.inject["env_create"] = [FakeError("quota", "max_envs_live")]
    with pytest.raises(brokermod.BrokerError):
        run(broker.call("env_create", {}))  # no wait_quota


def _capacity_broker(fake):
    clock = {"t": 0.0}
    sleeps = []

    async def sleep(seconds):
        sleeps.append(seconds)
        clock["t"] += seconds
        await asyncio.sleep(0)

    broker = brokermod.AsyncBroker(fake, threads=2, sleep=sleep, clock=lambda: clock["t"])
    return broker, sleeps


def test_provider_capacity_is_waited_on_with_backoff_and_a_fresh_request_id():
    fake = FakeClient()
    spec = {"services": {"main": {"image": "i1"}}}
    fake.inject["env_create"] = [FakeError("quota", "provider_capacity", "the env provider is at capacity")] * 3
    broker, sleeps = _capacity_broker(fake)
    events = []
    broker._on_event = events.append
    created = run(broker.call("env_create", spec, wait_quota=True, quota_max_sec=3600.0))
    creates = [c for c in fake.calls if c[0] == "env_create"]
    assert created["env_id"] in fake.envs and len(creates) == 4
    assert len({c[2]["request_id"] for c in creates}) == 4  # a refused create made nothing
    assert sleeps == [5.0, 10.0, 20.0] and broker.counters["capacity_waits"] == 3
    assert [e["wait"] for e in events if e["kind"] == "capacity_wait"] == [5.0, 10.0, 20.0]
    assert broker.counters["quota_waits"] == 0


def test_provider_capacity_wait_is_bounded_and_needs_wait_quota():
    fake = FakeClient()
    spec = {"services": {"main": {"image": "i1"}}}
    fake.inject["env_create"] = [FakeError("quota", "provider_capacity", "at capacity")] * 50
    broker, sleeps = _capacity_broker(fake)
    with pytest.raises(brokermod.BrokerError) as info:
        run(broker.call("env_create", spec, wait_quota=True, quota_max_sec=3600.0))
    assert (info.value.code, info.value.field) == ("quota", "provider_capacity")
    assert sleeps == [5.0, 10.0, 20.0, 40.0, 60.0, 60.0, 60.0, 60.0, 60.0, 60.0, 60.0, 60.0, 60.0, 60.0, 60.0,
                      60.0, 60.0]
    assert sum(sleeps) <= 900.0
    # The caller's own quota bound cuts the wait shorter.
    broker, sleeps = _capacity_broker(fake)
    with pytest.raises(brokermod.BrokerError):
        run(broker.call("env_create", spec, wait_quota=True, quota_max_sec=40.0))
    assert sleeps == [5.0, 10.0, 20.0]
    # Without wait_quota the refusal is raised at once.
    broker, sleeps = _capacity_broker(fake)
    with pytest.raises(brokermod.BrokerError) as info:
        run(broker.call("env_create", spec))
    assert info.value.field == "provider_capacity" and sleeps == []


def test_sandbox_start_waits_on_provider_capacity_before_any_command_runs(tmp_path, restore_signals):
    mgr, fake = make_manager(tmp_path)
    fake.inject["env_create"] = [FakeError("quota", "provider_capacity", "at capacity")] * 2

    async def flow():
        sandbox = await mgr.acquire(swe_spec("agent"))
        await sandbox.exec("echo hi")
        await mgr.release(sandbox)

    run(flow())
    assert fake.names().count("env_create") == 3
    assert mgr.broker.counters["capacity_waits"] == 2


def test_put_and_fetch_round_trip_through_stages():
    fake = FakeClient()
    fake.envs["e1"] = {"state": "ready", "handle": "i1", "spec": {}}
    broker = make_broker(fake)
    data = os.urandom(40 << 20)  # three 16 MiB frames
    run(broker.put_file("e1", "/opt/x/blob.bin", data, mode=0o600))
    assert fake.files[("e1", "/opt/x/blob.bin")] == (data, 0o600)
    frames = [c for c in fake.calls if c[0] == "stage_put"]
    assert [c[2]["final"] for c in frames] == [False, False, True]
    sink = io.BytesIO()
    run(broker.fetch_tar("e1", "/opt/x/blob.bin", sink))
    with tarfile.open(fileobj=io.BytesIO(sink.getvalue())) as archive:
        assert archive.extractfile(archive.getmembers()[0]).read() == data


def test_from_environment_loads_the_endpoint_client(tmp_path, monkeypatch):
    (tmp_path / "rsi_sandbox_client.py").write_text(
        "class SandboxClient:\n    def capabilities(self):\n        return {'version': 1, 'versions': [1, 2]}\n")
    monkeypatch.setenv("RSI_SANDBOX_PYTHONPATH", str(tmp_path))
    monkeypatch.delitem(sys.modules, "rsi_sandbox_client", raising=False)
    broker = brokermod.AsyncBroker.from_environment(threads=2)
    assert run(broker.capabilities())["versions"] == [1, 2]
    broker.close()
    monkeypatch.delitem(sys.modules, "rsi_sandbox_client", raising=False)
    monkeypatch.delenv("RSI_SANDBOX_PYTHONPATH")
    with pytest.raises(brokermod.BrokerError):
        brokermod.AsyncBroker.from_environment()


def test_client_side_backstop_kills_a_runaway_exec():
    clock = {"t": 0.0}

    class Hanging(FakeClient):
        def exec_wait(self, exec_id, stdout_offset=0, stderr_offset=0, wait_sec=25, max_bytes=1 << 20):
            clock["t"] += 30.0
            return super().exec_wait(exec_id, stdout_offset, stderr_offset, wait_sec, max_bytes)

        def exec_kill(self, exec_id, signal="TERM", scope="group"):
            super().exec_kill(exec_id, signal, scope)
            self.execs[exec_id].update(state="killed", exit_code=137, reason="interrupt")
            return {}

    def running(fake, env_id, argv, cwd, env, user, timeout):
        return "running", None, b"so far", b""

    fake = Hanging(running)
    fake.envs["e1"] = {"state": "ready", "handle": "i1", "spec": {}}
    broker = brokermod.AsyncBroker(fake, threads=2, sleep=_no_sleep, clock=lambda: clock["t"])
    outcome = run(broker.run("e1", ["sleep", "999"], timeout_sec=10))
    kills = [c for c in fake.calls if c[0] == "exec_kill"]
    assert kills and kills[0][1][1:] == ("KILL", "group")
    assert outcome.killed_by_client and outcome.state == "killed"


# Configuration and the network guard.


def test_config_refuses_unsafe_or_unknown_settings(tmp_path):
    backend = _backend()
    good = cfg(tmp_path)
    assert backend.BackendConfig.from_dict(good).lifetime_sec == 14400
    bad = [
        {"agent_network": "public"},  # SWE-V agent sandboxes reach only the model
        {"verify_network_default": "public"},
        {"mode": "scroe"},
        {"surprise": 1},
        {"benchmark": "tb", "relay": True},
        {"mode": "gate-swe-online", "relay": True},
        {"online_verify_env": {"PIP_INDEX_URL": "x"}},
        {"public_verify_ids": ["psf__requests-1142"], "network_allowed_path": None},
        {"lifetime_sec": 0},
    ]
    for override in bad:
        with pytest.raises(ValueError):
            backend.BackendConfig.from_dict({**good, **override})
    path = tmp_path / "c.json"
    path.write_text(json.dumps(good))
    assert backend.BackendConfig.from_json(path).benchmark == "swe"


def test_public_ids_outside_the_approved_set_are_refused(tmp_path, restore_signals):
    backend = _backend()
    with pytest.raises(ValueError):
        backend.RsiSandboxManager(2, cfg(tmp_path, public_verify_ids=["django__django-12050"]),
                                  broker=make_broker(FakeClient()), layers=backend.NoLayers(),
                                  mirror=backend.NoMirror())


def test_network_grade_file_is_read_and_checked(tmp_path, restore_signals):
    backend = _backend()
    mgr, _ = make_manager(tmp_path, network_grade_path=str(NETWORK_GRADE))
    frozen = json.loads(NETWORK_GRADE.read_text())["public_verify"]
    assert mgr.public_verify == frozenset(frozen)
    assert mgr.network_for("verify", "sphinx-doc__sphinx-7985") == "public"
    widened = tmp_path / "widened.json"
    widened.write_text(json.dumps({"format": 1, "status": "frozen", "source": "x",
                                   "public_verify": frozen + [SWE_TASK]}))
    with pytest.raises(ValueError, match="outside the approved set"):
        backend.RsiSandboxManager(2, cfg(tmp_path, network_grade_path=str(widened)),
                                  broker=make_broker(FakeClient()), layers=backend.NoLayers(),
                                  mirror=backend.NoMirror())
    with pytest.raises(ValueError, match="differ"):
        backend.RsiSandboxManager(2, cfg(tmp_path, network_grade_path=str(NETWORK_GRADE),
                                         public_verify_ids=frozen[:1]),
                                  broker=make_broker(FakeClient()), layers=backend.NoLayers(),
                                  mirror=backend.NoMirror())


def test_network_guard_is_mode_aware(tmp_path, restore_signals):
    frozen = json.loads(NETWORK_GRADE.read_text())["public_verify"]
    mgr, _ = make_manager(tmp_path, public_verify_ids=frozen)
    assert mgr.network_for("agent", "psf__requests-1142") == "none"
    assert mgr.network_for("verify", "psf__requests-1142") == "public"
    assert mgr.network_for("verify", SWE_TASK) == "none"
    online, _ = make_manager(tmp_path / "online", mode="gate-swe-online")
    assert online.network_for("verify", SWE_TASK) == "public"
    assert online.network_for("agent", SWE_TASK) == "none"
    tb, _ = make_manager(tmp_path / "tb", benchmark="tb", agent_network="public")
    assert tb.network_for("agent", TB_TASK) == "public"


def test_live_envs_get_the_guarded_network(tmp_path, restore_signals):
    mgr, fake = make_manager(tmp_path, public_verify_ids=["psf__requests-1142"])

    async def flow():
        a = await mgr.acquire(swe_spec("agent", "psf__requests-1142"))
        await mgr.release(a)
        v = await mgr.acquire(swe_spec("verify", "psf__requests-1142"))
        await mgr.release(v)
        w = await mgr.acquire(swe_spec("verify"))
        await mgr.release(w)
        await mgr.shutdown()

    run(flow())
    networks = [c[1][0]["network"] for c in fake.calls if c[0] == "env_create"]
    assert networks == ["none", "public", "none"]
    summary = json.loads((tmp_path / "records" / f"backend-{os.getpid()}.json").read_text())
    assert summary["counters"]["env_counts"] == {"swe/agent/none": 1, "swe/verify/public": 1, "swe/verify/none": 1}


# Env shape, phase and lifecycle.


def test_env_spec_shape_lifetime_and_phase(tmp_path, restore_signals):
    mgr, fake = make_manager(tmp_path)

    async def flow():
        agent = await mgr.acquire(swe_spec("agent"))
        verify = await mgr.acquire(swe_spec("verify"))
        assert (agent.phase, verify.phase) == ("agent", "verify")
        await mgr.release(agent)
        await mgr.release(verify)

    run(flow())
    spec = [c[1][0] for c in fake.calls if c[0] == "env_create"][0]
    assert spec["lifetime_sec"] == 14400 and spec["disk_mb"] == 10240 and spec["network"] == "none"
    assert list(spec["services"]) == ["main"]
    service = spec["services"]["main"]
    assert service["cpus"] == 4 and service["memory_mb"] == 8192 and service["user"] == "root"
    assert service["command"] == ["sleep", "infinity"] and service["working_dir"] == "/testbed"
    assert service["image"].startswith("i")


def test_pulls_are_reference_counted_and_released_after_the_last_sandbox(tmp_path, restore_signals):
    mgr, fake = make_manager(tmp_path)

    async def flow():
        a, b = await asyncio.gather(mgr.acquire(swe_spec("agent")), mgr.acquire(swe_spec("verify")))
        assert a.handle == b.handle
        await mgr.release(a)
        assert fake.released == []  # b still uses it
        await mgr.release(b)

    run(flow())
    assert len(fake.pulls) == 1 and len(fake.released) == 1 and not fake.handles


def test_linger_keeps_the_handle_from_agent_to_verify_and_shutdown_releases_it(tmp_path, restore_signals):
    mgr, fake = make_manager(tmp_path, handle_linger_sec=600)

    async def flow():
        a = await mgr.acquire(swe_spec("agent"))
        await mgr.release(a)
        v = await mgr.acquire(swe_spec("verify"))
        await mgr.release(v)
        assert fake.released == []
        await mgr.shutdown()

    run(flow())
    assert len(fake.pulls) == 1 and len(fake.released) == 1 and not fake.handles


def test_handle_cap_quota_releases_idle_handles_first(tmp_path, restore_signals):
    mgr, fake = make_manager(tmp_path, handle_linger_sec=600)

    async def flow():
        a = await mgr.acquire(swe_spec("agent"))
        await mgr.release(a)
        fake.inject["image_pull"] = [FakeError("quota", "image", "too many live image handles")]
        b = await mgr.acquire(swe_spec("agent", "astropy__astropy-12907"))
        await mgr.release(b)
        await mgr.shutdown()

    run(flow())
    names = fake.names()
    assert len(fake.released) == 2 and len(fake.pulls) == 2
    last_pull = len(names) - 1 - names[::-1].index("image_pull")
    assert names.index("image_release") < last_pull  # the idle handle went before the retried pull


def test_quota_and_busy_are_retried_before_any_command_runs(tmp_path, restore_signals):
    mgr, fake = make_manager(tmp_path)
    fake.inject["image_pull"] = [FakeError("quota", "max_jobs_running")] * 3
    fake.inject["env_create"] = [FakeError("quota", "max_envs_live"), FakeError("busy", "requests")]
    fake.inject["env_start"] = [FakeError("busy", "requests")]

    async def flow():
        sandbox = await mgr.acquire(swe_spec("agent"))
        names_at_start = list(fake.names())
        await sandbox.exec("echo hi")
        await mgr.release(sandbox)
        return names_at_start

    names = run(flow())
    # Every retry happened inside start(); NEL's first command came after it.
    assert names.count("image_pull") == 4 and names.count("env_create") == 3 and names.count("env_start") == 2
    nel_cmds = [c for c in fake.calls if c[0] == "exec_start" and c[1][2][-1] == "echo hi"]
    assert len(nel_cmds) == 1 and fake.calls.index(nel_cmds[0]) >= len(names)


def test_derived_qemu_tasks_are_refused_while_pins_are_null(tmp_path, restore_signals):
    backend = _backend()
    mgr, fake = make_manager(tmp_path, benchmark="tb", agent_network="public", pins_path=str(unpinned_derived(tmp_path)))
    with pytest.raises(backend.SandboxInfraError, match="not pinned"):
        run(mgr.acquire(tb_spec("qemu-startup", "alexgshaw/qemu-startup:20251031")))
    assert fake.pulls == [] and not any(c[0] == "env_create" for c in fake.calls)
    faults = records(tmp_path, "faults.jsonl")
    assert faults and faults[-1]["kind"] == "start"
    # provision reports the pending pins without refusing the shard
    from nemo_evaluator.sandbox.base import ImageBuildRequest, ImageSpec

    run(mgr.provision([ImageBuildRequest(specs=[ImageSpec(image="nel-harbor/x/qemu-startup:1",
                                                          source={"task_dir": "/tmp/ds/qemu-startup"})])]))
    assert records(tmp_path, "faults.jsonl")[-1]["kind"] == "pending_pin"
    with pytest.raises(backend.SandboxInfraError):
        run(mgr.provision([ImageBuildRequest(specs=[ImageSpec(image="nel-harbor/x/nope:1",
                                                              source={"task_dir": "/tmp/ds/nope"})])]))


def test_python311_is_checked_in_every_swe_sandbox(tmp_path, restore_signals):
    backend = _backend()

    def no_python(fake, env_id, argv, cwd, env, user, timeout):
        if argv[0] == PY311:
            return "exited", 127, b"", b"sh: python3.11: not found\n"
        return default_handler(fake, env_id, argv, cwd, env, user, timeout)

    mgr, fake = make_manager(tmp_path, fake=FakeClient(no_python))
    with pytest.raises(backend.SandboxInfraError, match="V3-OC-10"):
        run(mgr.acquire(swe_spec("verify")))
    destroyed = [c for c in fake.calls if c[0] == "env_destroy"]
    assert len(destroyed) == 1 and fake.released and not fake.handles  # nothing leaks
    tb, tb_fake = make_manager(tmp_path / "tb", fake=FakeClient(no_python), benchmark="tb", agent_network="public")

    async def flow():
        sandbox = await tb.acquire(tb_spec())
        await tb.release(sandbox)

    run(flow())  # TB2.1 images need no python3.11
    assert not any(c[0] == "exec_start" and c[1][2][0] == PY311 for c in tb_fake.calls)


# Exec semantics.


CASES = [
    ("echo hi", None, None, None),
    ("ls -la", "/testbed", None, None),
    ("python -c 'print(1)'", None, {"A": "1", "B": "two words"}, None),
    ('echo "$HOME" && cat /x', "/tmp/dir with space", {"K": "v'q"}, None),
    ("whoami", None, None, "nobody"),
    ("id -u", "/app", {"X": "1"}, 1000),
    ("printf '%s\\n' \"a'b\"", "/", {"LLM_BASE_URL": "http://127.0.0.1:4000/s/abc"}, "root"),
    ("", None, {}, None),
    ("cat <<'EOF'\nmulti\nline\nEOF\n", "/testbed", None, "user name"),
]


def test_command_strings_equal_ecs_fargate_exec_case_table(tmp_path, restore_signals):
    backend = _backend()
    from nemo_evaluator.sandbox.base import ExecResult, SandboxSpec
    from nemo_evaluator.sandbox.ecs_fargate import EcsFargateConfig, EcsFargateSandbox

    captured = []

    class Capture:
        async def exec(self, cmd, *, timeout=300):
            captured.append((cmd, timeout))
            return ExecResult("", "", 0)

    reference = EcsFargateSandbox(SandboxSpec(image="x"), ecs_config=EcsFargateConfig())
    reference._exec_client = Capture()
    mgr, fake = make_manager(tmp_path)

    async def flow():
        sandbox = await mgr.acquire(swe_spec("agent"))
        for command, cwd, env, user in CASES:
            await reference.exec(command, 33.7, cwd=cwd, env=env, user=user)
            if not backend.ecs_shell_command(command, cwd, env, user):
                # the exec server answers an empty cmd with HTTP 400 (raised)
                with pytest.raises(RuntimeError, match="HTTP 400"):
                    await sandbox.exec(command, 33.7, cwd=cwd, env=env, user=user)
                continue
            await sandbox.exec(command, 33.7, cwd=cwd, env=env, user=user)
        await mgr.release(sandbox)

    run(flow())
    ours = [c for c in fake.calls if c[0] == "exec_start" and c[1][2][0] == "/usr/bin/env"
            and c[1][2][-2] == "-c" and not c[1][2][-1].startswith(("printf", "IFS"))]
    sent = [(case, item) for case, item in zip(CASES, captured) if item[0]]
    assert len(ours) == len(sent) == len(CASES) - 1 and len(captured) == len(CASES)
    for (case, (cmd, timeout)), call in zip(sent, ours):
        argv, kwargs = call[1][2], call[2]
        assert argv[-1] == cmd == backend.ecs_shell_command(*case)
        assert kwargs["timeout_sec"] == timeout == 33
        assert argv[-3] == "/usr/bin/bash" and argv[:2] == ["/usr/bin/env", "-i"]
        assert kwargs["env"] == {} and kwargs["user"] == "root" and kwargs["merge_stderr"] is False
        assert kwargs["cwd"] == "/testbed"


def test_login_environment_is_the_captured_one(tmp_path, restore_signals):
    _nel()
    from nemo_evaluator.sandbox.base import OutsideEndpoint

    mgr, fake = make_manager(tmp_path)

    async def flow():
        sandbox = await mgr.acquire(swe_spec("agent"), outside_endpoints=[
            OutsideEndpoint(url="http://localhost:4123/s/0123456789abcdef", env_var="MODEL_BASE_URL")])
        await sandbox.exec("env")
        await mgr.release(sandbox)
        return sandbox

    sandbox = run(flow())
    capture = [c for c in fake.calls if c[0] == "exec_start" and "/proc/self/environ" in c[1][2][-1]][0]
    argv = capture[1][2]
    start_env = argv[2:argv.index("/bin/sh")]
    assert start_env[:3] == ["PATH=/opt/miniconda3/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
                             "TZ=Etc/UTC", "HOME=/root"]
    assert f"HARBOR_TASK_DIR=/tmp/ds/{SWE_TASK}" in start_env
    assert "MODEL_BASE_URL=http://127.0.0.1:4123/s/0123456789abcdef" in start_env
    assert argv[argv.index("/bin/sh") + 1] == "-lc"
    assert argv[-1].endswith("exec cat /proc/self/environ")  # as the reference start execs its exec server
    env_exec = [c for c in fake.calls if c[0] == "exec_start" and c[1][2][-1] == "env"][0][1][2]
    assert env_exec[2:-3] == ["OMP_NUM_THREADS=4", "PYTHON_CPU_COUNT=4", "PYTEST_XDIST_AUTO_NUM_WORKERS=4",
                              "PATH=/root/.local/bin:/opt/miniconda3/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:"
                              "/usr/bin:/sbin:/bin", "HOME=/root", "TZ=Etc/UTC", "PWD=/testbed", "SHLVL=0",
                              "TB_EXEC_PORT=19542", "TB_EXEC_BIND=127.0.0.1"]
    assert sandbox.resolved_endpoint_url("MODEL_BASE_URL") == "http://127.0.0.1:4123/s/0123456789abcdef"


def _cpu_handler(capture_facts=b"", which_facts=b"", image_omp=None):
    """The default fake with the CPU facts lines of a 48 CPU host in the probes' output."""
    def handler(fake, env_id, argv, cwd, env, user, timeout):
        if argv and "/proc/self/environ" in argv[-1]:
            env_part = ENV_PART + (f"OMP_NUM_THREADS={image_omp}\0".encode() if image_omp else b"")
            return ("exited", 0, b"profile noise\n" + capture_facts + b"\x01D153B\x01/usr/bin/bash\x01D153S\x01"
                    + env_part, b"")
        if argv and argv[-1].startswith("IFS=:;"):
            return "exited", 0, b"/usr/bin/bash" + which_facts, b""
        return default_handler(fake, env_id, argv, cwd, env, user, timeout)
    return handler


CGROUP2 = b"\x01D153C\x01cpu.max=200000 100000\n\x01D153C\x01nproc=48\n"


def test_cpu_count_is_the_smallest_of_shape_cgroup_and_nproc():
    """WP7 e4: the d153 Harbor environment's rule (d153rl/harbor_env.py cpu_count) on the SWE path."""
    backend = _backend()
    assert backend.CPU_VARS == ("OMP_NUM_THREADS", "PYTHON_CPU_COUNT", "PYTEST_XDIST_AUTO_NUM_WORKERS")
    facts = backend.parse_cpu_facts(b"noise cpu.max=1 1\n" + CGROUP2 + b"\x01D153C\x01other=1\n")
    assert facts == {"cpu.max": "200000 100000", "nproc": "48"}
    assert backend.cpu_count(facts, 4) == (2, "cgroup")
    assert backend.cpu_count({"cpu.max": "max 100000", "nproc": "48"}, 4.0) == (4, "shape")
    assert backend.cpu_count({"cfs": "150000 100000", "nproc": "48"}, 8) == (2, "cgroup")
    assert backend.cpu_count({"cfs": "-1 100000", "nproc": "3"}, 8) == (3, "nproc")
    assert backend.cpu_count({"nproc": "x"}, 4) == (4, "shape") and backend.cpu_count({}, 0.5) == (1, "shape")
    assert backend.cpu_environment(2) == dict.fromkeys(backend.CPU_VARS, "2")
    assert backend.CAPTURE_SCRIPT.startswith(backend.CPU_FACTS) and backend.WHICH_BASH_CPUS.endswith(backend.CPU_FACTS)
    assert "env -u OMP_NUM_THREADS -u OMP_THREAD_LIMIT nproc" in backend.CPU_FACTS
    harbor_env = (TOOLS / "rl" / "d153rl" / "harbor_env.py").read_text()
    assert 'CPU_VARS = ("OMP_NUM_THREADS", "PYTHON_CPU_COUNT", "PYTEST_XDIST_AUTO_NUM_WORKERS")' in harbor_env
    assert "env -u OMP_NUM_THREADS -u OMP_THREAD_LIMIT nproc" in harbor_env


def test_every_exec_gets_the_cgroup_cpu_count_below_the_images_own(tmp_path, restore_signals):
    """WP7 e4: a 4 vCPU sandbox on a 48 CPU host (V3_PLAN.md: raw nproc read 48) gets the cgroup's count in
    OMP_NUM_THREADS, PYTHON_CPU_COUNT and PYTEST_XDIST_AUTO_NUM_WORKERS on every exec, through the login capture
    and through the bash lookup after the layers; a value the image sets itself wins."""
    for layers, handler, want in ((None, _cpu_handler(capture_facts=CGROUP2), "2"),
                                  (FakeLayers(), _cpu_handler(which_facts=CGROUP2), "2"),
                                  (None, _cpu_handler(capture_facts=CGROUP2, image_omp=1), None)):
        extra = {"layers": layers} if layers else {}
        mgr, fake = make_manager(tmp_path, fake=FakeClient(handler), **extra)

        async def flow():
            sandbox = await mgr.acquire(swe_spec("agent"))
            await sandbox.exec("nproc")
            await mgr.release(sandbox)
            return sandbox

        sandbox = run(flow())
        argv = [c for c in fake.calls if c[0] == "exec_start" and c[1][2][-1] == "nproc"][0][1][2]
        env = dict(a.split("=", 1) for a in argv[2:argv.index("-c") - 1])
        assert sandbox.cpus == 2 and sandbox.cpus_source == "cgroup"
        if want:
            assert {k: env[k] for k in ("OMP_NUM_THREADS", "PYTHON_CPU_COUNT", "PYTEST_XDIST_AUTO_NUM_WORKERS")} == \
                dict.fromkeys(("OMP_NUM_THREADS", "PYTHON_CPU_COUNT", "PYTEST_XDIST_AUTO_NUM_WORKERS"), want)
            assert sandbox.login_env["PYTHON_CPU_COUNT"] == want
        else:
            assert env["OMP_NUM_THREADS"] == "1" and env["PYTHON_CPU_COUNT"] == "2"
        if layers:
            lookup = [c for c in fake.calls if c[0] == "exec_start" and c[1][2][-1].startswith("IFS=:;")][0][1][2]
            assert lookup[-1] == _backend().WHICH_BASH_CPUS and sandbox._shell == "/usr/bin/bash"
        start = [r for r in records(tmp_path, "sandboxes.jsonl") if r.get("kind") == "start" or r.get("event") == "start"]
        assert start and start[-1].get("cpus") == 2 and start[-1].get("cgroup") == 2.0 and start[-1].get("nproc") == "48"


def test_resolved_endpoint_equals_the_reference_route():
    backend = _backend()
    from nemo_evaluator.config.sandboxes import SshSidecarConfig
    from nemo_evaluator.sandbox.base import OutsideEndpoint
    from nemo_evaluator.sandbox.ecs_fargate import _OutsideEndpointRouting

    for url in ("http://localhost:4000/s/abcdef0123456789", "http://0.0.0.0:41234/s/0011223344556677",
                "http://127.0.0.1:4000/v1/s/ffeeddccbbaa9988"):
        endpoint = OutsideEndpoint(url=url, env_var="MODEL_BASE_URL")
        routing = _OutsideEndpointRouting.for_exec_server(
            [endpoint], SshSidecarConfig(public_key_secret_arn="a", private_key_secret_arn="b",
                                         exec_server_port=19542))
        assert backend.resolve_endpoint(url) == routing.resolved_endpoint_url("MODEL_BASE_URL")


def test_timeout_maps_to_rc_124(tmp_path, restore_signals):
    def slow(fake, env_id, argv, cwd, env, user, timeout):
        if argv[-1] == "sleep 100":
            return "timed_out", 143, b"partial", b"partial err"
        return default_handler(fake, env_id, argv, cwd, env, user, timeout)

    mgr, fake = make_manager(tmp_path, fake=FakeClient(slow))

    async def flow():
        sandbox = await mgr.acquire(swe_spec("agent"))
        result = await sandbox.exec("sleep 100", timeout_sec=7.9)
        await mgr.release(sandbox)
        return result

    result = run(flow())
    assert (result.stdout, result.stderr, result.return_code) == ("", "timed out after 7s", 124)
    assert [c for c in fake.calls if c[0] == "exec_start"][-1][2]["timeout_sec"] == 7


def test_streams_stay_separate_and_lost_execs_raise_connection_error(tmp_path, restore_signals):
    backend = _backend()
    from nemo_evaluator.errors import InfraError
    from nemo_evaluator.solvers.harbor import _INFRA_ERROR_NAMES

    def streams(fake, env_id, argv, cwd, env, user, timeout):
        if argv[-1] == "both":
            return "exited", 3, b"out-line\n", "err-line \u00e9\n".encode()
        if argv[-1] == "lost":
            return "lost", None, b"", b""
        if argv[-1] == "deadline":
            return "killed", 137, b"", b""
        return default_handler(fake, env_id, argv, cwd, env, user, timeout)

    mgr, fake = make_manager(tmp_path, fake=FakeClient(streams))

    async def flow():
        sandbox = await mgr.acquire(swe_spec("agent"))
        result = await sandbox.exec("both")
        errors = []
        for command in ("lost", "deadline"):
            with pytest.raises(builtins.ConnectionError) as info:
                await sandbox.exec(command)
            errors.append(info.value)
        await mgr.release(sandbox)
        return result, errors

    result, errors = run(flow())
    assert (result.stdout, result.stderr, result.return_code) == ("out-line\n", "err-line \u00e9\n", 3)
    for error in errors:
        assert type(error).__name__ == "ConnectionError" and type(error).__name__ in _INFRA_ERROR_NAMES
        assert isinstance(error, InfraError) and isinstance(error, backend.SandboxConnectionError)


def test_commands_over_the_argv_cap_are_staged(tmp_path, restore_signals):
    backend = _backend()
    mgr, fake = make_manager(tmp_path)
    command = "printf '%s' '" + "y" * (70 * 1024) + "'\n\n"

    async def flow():
        sandbox = await mgr.acquire(swe_spec("agent"))
        await sandbox.exec(command, cwd="/testbed", env={"A": "1"})
        await mgr.release(sandbox)
        return sandbox

    sandbox = run(flow())
    staged = [(path, data) for (env_id, path), data in fake.files.items() if path.startswith("/opt/d153/run/cmd-")]
    assert len(staged) == 1
    path, (data, mode) = staged[0]
    expected = backend.ecs_shell_command(command, "/testbed", {"A": "1"}, None)
    assert data == expected.encode() and mode == 0o600
    argv = [c for c in fake.calls if c[0] == "exec_start"][-1][1][2]
    assert argv[-6:] == ["/bin/sh", "-c", backend.STAGED_WRAPPER, "sh", path, "/usr/bin/bash"]
    assert backend.argv_bytes(argv) <= 64 * 1024 and sandbox.counters["staged"] == 1
    assert mgr.counters["staged_commands"] == 1


def test_staged_wrapper_runs_the_exact_bash_c_command(tmp_path):
    backend = _backend()
    bash = "/bin/bash"
    if not Path(bash).exists():
        pytest.skip("no /bin/bash here")
    command = 'printf "%s|" "$0"; printf "%s" "$BASH_EXECUTION_STRING" | od -An -c | tr -d " \\n"\n\n\n'
    script = tmp_path / "cmd-1.sh"
    script.write_bytes(command.encode())
    out = subprocess.run(["/bin/sh", "-c", backend.STAGED_WRAPPER, "sh", str(script), bash],
                         capture_output=True, text=True, check=True).stdout
    direct = subprocess.run([bash, "-c", command], capture_output=True, text=True, check=True).stdout
    assert out == direct and out.startswith(bash + "|") and out.endswith("\\n\\n\\n")
    assert not script.exists()


def test_e2big_commands_get_the_exec_server_answer(tmp_path, restore_signals):
    mgr, fake = make_manager(tmp_path)
    huge = "echo " + "z" * (128 * 1024)

    async def flow():
        sandbox = await mgr.acquire(swe_spec("agent"))
        before = len(fake.execs)
        result = await sandbox.exec(huge)
        assert len(fake.execs) == before  # nothing ran
        await mgr.release(sandbox)
        return result

    result = run(flow())
    assert (result.stdout, result.return_code) == ("", -1)
    assert result.stderr == "[Errno 7] Argument list too long: '/usr/bin/bash'"


def _reference_refusal(command):
    """What the exec server's ``subprocess.run(cmd, shell=True, ...)``
    raises for ``command`` here (its handler turns it into rc -1)."""
    try:
        subprocess.run(command, shell=True, executable="/bin/sh", capture_output=True, timeout=5)
    except Exception as error:  # noqa: BLE001
        return str(error)
    return None


def test_exec_server_refusals_are_answered_as_the_reference(tmp_path, restore_signals):
    mgr, fake = make_manager(tmp_path)
    nul, surrogate = "echo a\x00b", "echo \ud800x"

    async def flow():
        sandbox = await mgr.acquire(swe_spec("agent"))
        before = len(fake.execs)
        with pytest.raises(RuntimeError) as info:
            await sandbox.exec("")
        results = [await sandbox.exec(nul), await sandbox.exec(surrogate, timeout_sec=0)]
        assert len(fake.execs) == before  # nothing ran
        await mgr.release(sandbox)
        return str(info.value), results

    empty, (r_nul, r_sur) = run(flow())
    assert empty == 'POST /exec failed (HTTP 400): {"error": "missing \'cmd\'"}'
    assert (r_nul.stdout, r_nul.stderr, r_nul.return_code) == ("", _reference_refusal(nul), -1)
    assert r_nul.stderr == "embedded null byte"
    assert (r_sur.stdout, r_sur.stderr, r_sur.return_code) == ("", _reference_refusal(surrogate), -1)
    assert "surrogates not allowed" in r_sur.stderr


def test_commands_the_broker_cannot_carry_are_staged(tmp_path, restore_signals):
    """Non ASCII text under the 64 KiB argv cap can pass the client's JSON
    control limit (each character escaped), and surrogate escapes are bytes
    the broker's UTF-8 argv cannot hold; both reach bash through a file."""
    backend = _backend()
    mgr, fake = make_manager(tmp_path)
    wide = "printf '%s' '" + "é" * 30000 + "'"  # 60 KB as UTF-8, about 180 KB as JSON
    raw = "printf '%s' 'a\udcffb'"  # the reference passed byte 0xff to bash

    async def flow():
        sandbox = await mgr.acquire(swe_spec("agent"))
        results = [await sandbox.exec(wide), await sandbox.exec(raw)]
        await mgr.release(sandbox)
        return sandbox, results

    sandbox, results = run(flow())
    assert all(r.return_code == 0 for r in results) and sandbox.counters["staged"] == 2
    staged = {path: data for (_, path), (data, _) in fake.files.items() if path.startswith("/opt/d153/run/cmd-")}
    in_order = [staged[p] for p in sorted(staged, key=lambda p: int(p.split("cmd-")[1].split("-")[0]))]
    assert in_order == [wide.encode(), b"printf '%s' 'a\xffb'"]
    for call in [c for c in fake.calls if c[0] == "exec_start"][-2:]:
        assert call[1][2][-6:-3] == ["/bin/sh", "-c", backend.STAGED_WRAPPER]
        assert backend.control_bytes(call[1][2]) < 128 * 1024 and all(_utf8(a) for a in call[1][2])


def test_module_mirror_builds_off_the_loop_and_names_the_instance(tmp_path, restore_signals):
    backend = _backend()
    seen = {}
    archive = tmp_path / "inst.tar"
    with tarfile.open(archive, "w") as out:
        data = b"<html></html>"
        info = tarfile.TarInfo("simple/index.html")
        info.size = len(data)
        out.addfile(info, io.BytesIO(data))
    daemon = tmp_path / "pymirrord.py"
    daemon.write_text("# daemon\n")

    class Module:
        __file__ = str(tmp_path / "pymirror.py")

        @staticmethod
        def archive_for(instance_id, mirror_dir=None):
            seen["archive"] = (instance_id, mirror_dir, threading.current_thread() is threading.main_thread())
            return archive

        @staticmethod
        def verify_env(port=24690, instance_id=None, *, root="/opt/d153/mirror", network="none"):
            seen["env"] = (port, instance_id, root, network)
            return {"PIP_INDEX_URL": f"http://127.0.0.1:{port}/simple"}

    mgr, fake = make_manager(tmp_path, mirror=backend.ModuleMirror(Module, "/m"))

    async def flow():
        verify = await mgr.acquire(swe_spec("verify"))
        await mgr.release(verify)

    run(flow())
    assert seen["archive"] == (SWE_TASK, "/m", False)  # built in a worker thread
    assert seen["env"] == (24690, SWE_TASK, "/opt/d153/mirror", "none")
    assert ("/opt/d153/mirror/simple/index.html" in {path for (_, path) in fake.files})
    # The network is part of the interface: never dropped, never guessed.
    with pytest.raises(ValueError, match="verify network"):
        backend.ModuleMirror(Module, "/m").verify_env(24690, SWE_TASK, network="host")

    class Old:
        @staticmethod
        def verify_env(port=24690, instance_id=None, *, root="/opt/d153/mirror"):
            return {"HTTPS_PROXY": f"http://127.0.0.1:{port}"}

    with pytest.raises(TypeError):
        backend.ModuleMirror(Old).verify_env(24690, SWE_TASK, network="public")


def test_upload_download_and_missing_files(tmp_path, restore_signals):
    mgr, fake = make_manager(tmp_path)
    local = tmp_path / "local"
    (local / "sub").mkdir(parents=True)
    (local / "a.sh").write_text("echo a\n")
    (local / "a.sh").chmod(0o755)
    (local / "sub" / "b.txt").write_bytes(b"\x00\x01binary")
    (local / "empty").mkdir()

    async def flow():
        sandbox = await mgr.acquire(swe_spec("verify"))
        await sandbox.upload(local / "a.sh", "/tests/a.sh")
        await sandbox.upload(local, "/solution")
        out = tmp_path / "down" / "b.txt"
        await sandbox.download("/solution/sub/b.txt", out)
        with pytest.raises(FileNotFoundError):
            await sandbox.download("/logs/verifier/reward.txt", tmp_path / "r.txt")
        await mgr.release(sandbox)
        return out

    out = run(flow())
    env_files = {path: value for (_, path), value in fake.files.items()}
    assert env_files["/tests/a.sh"] == (b"echo a\n", 0o644)  # the exec server writes 0644
    assert env_files["/solution/a.sh"] == (b"echo a\n", 0o644)
    assert env_files["/solution/sub/b.txt"][0] == b"\x00\x01binary"
    assert out.read_bytes() == b"\x00\x01binary"


# Collaborators: layers, mirror, relay.


class FakeLayers:
    def __init__(self):
        self.planned = []
        self.applied = []

    def plan(self, task_dir, phase):
        self.planned.append((task_dir, phase))
        return ["L_task"] + (["L_agent"] if phase == "agent" else [])

    async def apply(self, broker, env_id, plan, **context):
        self.applied.append((env_id, list(plan), context))

        class Result:
            login_env = {"PATH": "/root/.local/bin:/opt/miniconda3/bin:/usr/bin:/bin", "HOME": "/root"}
            seconds = 1.5

        return Result()


def test_layers_supply_the_login_environment(tmp_path, restore_signals):
    layers = FakeLayers()
    mgr, fake = make_manager(tmp_path, layers=layers)

    async def flow():
        sandbox = await mgr.acquire(swe_spec("agent"))
        await sandbox.exec("true")
        await mgr.release(sandbox)

    run(flow())
    assert layers.planned == [(f"/tmp/ds/{SWE_TASK}", "agent")]
    assert layers.applied[0][1] == ["L_task", "L_agent"]
    assert not any(c[0] == "exec_start" and "/proc/self/environ" in c[1][2][-1] for c in fake.calls)
    argv = [c for c in fake.calls if c[0] == "exec_start"][-1][1][2]
    assert "PATH=/root/.local/bin:/opt/miniconda3/bin:/usr/bin:/bin" in argv
    assert f"HARBOR_TASK_DIR=/tmp/ds/{SWE_TASK}" in argv  # the container env was there before the login shell
    assert "TB_EXEC_PORT=19542" in argv and "TB_EXEC_BIND=127.0.0.1" in argv  # the reference exec server's own


class FakeMirror:
    def __init__(self, root):
        self.root = root
        self.env_calls = []

    def archive_for(self, instance_id):
        path = self.root / instance_id
        (path / "simple" / "pip").mkdir(parents=True, exist_ok=True)
        (path / "simple" / "pip" / "index.html").write_text("<html></html>")
        return path

    def verify_env(self, port, instance_id=None, network="none"):
        self.env_calls.append((port, instance_id, network))
        return {"PIP_INDEX_URL": f"http://127.0.0.1:{port}/simple", "UV_DEFAULT_INDEX": f"http://127.0.0.1:{port}/simple"}

    def daemon(self):
        path = self.root / "pymirrord.py"
        path.write_text("# fake daemon\n")
        return path


def test_mirror_serves_verify_sandboxes_only(tmp_path, restore_signals):
    mirror = FakeMirror(tmp_path / "mirror")
    mgr, fake = make_manager(tmp_path, mirror=mirror)

    async def flow():
        agent = await mgr.acquire(swe_spec("agent"))
        await agent.exec("pip --version")
        await mgr.release(agent)
        verify = await mgr.acquire(swe_spec("verify"))
        await verify.exec("pip install -e .")
        await mgr.release(verify)

    run(flow())
    files = {path for (_, path) in fake.files}
    assert f"/opt/d153/mirror/{SWE_TASK}/simple/pip/index.html" in files or \
        "/opt/d153/mirror/simple/pip/index.html" in files
    assert "/opt/d153/pymirrord.py" in files
    daemon = [c for c in fake.calls if c[0] == "exec_start" and "/opt/d153/pymirrord.py" in c[1][2]]
    assert len(daemon) == 1 and daemon[0][1][2][:3] == [PY311, "-I", "-S"]
    pip_agent = [c for c in fake.calls if c[0] == "exec_start" and c[1][2][-1] == "pip --version"][0][1][2]
    pip_verify = [c for c in fake.calls if c[0] == "exec_start" and c[1][2][-1] == "pip install -e ."][0][1][2]
    assert not any(a.startswith("PIP_INDEX_URL=") for a in pip_agent)
    assert "PIP_INDEX_URL=http://127.0.0.1:24690/simple" in pip_verify
    assert mirror.env_calls == [(24690, SWE_TASK, "none")]  # instance and network named


def test_gate_online_uses_the_operator_env_not_the_mirror(tmp_path, restore_signals):
    mgr, fake = make_manager(tmp_path, mode="gate-swe-online", mirror=FakeMirror(tmp_path / "m"),
                             online_verify_env={"PIP_INDEX_URL": "http://gate.invalid/{instance_id}/simple"})

    async def flow():
        verify = await mgr.acquire(swe_spec("verify"))
        await verify.exec("true")
        await mgr.release(verify)

    run(flow())
    assert not any(path.startswith("/opt/d153/mirror") for (_, path) in fake.files)
    argv = [c for c in fake.calls if c[0] == "exec_start"][-1][1][2]
    assert f"PIP_INDEX_URL=http://gate.invalid/{SWE_TASK}/simple" in argv
    assert [c[1][0]["network"] for c in fake.calls if c[0] == "env_create"] == ["public"]


PUBLIC_GH_TASK = "matplotlib__matplotlib-20488"
GH_PROXY_KEYS = {"HTTPS_PROXY", "https_proxy", "NO_PROXY", "no_proxy", "REQUESTS_CA_BUNDLE"}


def _ghraw_mirror(root, pymirror):
    """A one wheel mirror whose lock gives the public verify instance
    (matplotlib 20488) and an offline one (django 12050) a recorded GitHub
    raw response each, as the committed lock does."""
    (root / "files").mkdir(parents=True)
    wheel = b"PK\x05\x06" + b"\0" * 18
    name = "d153probe-1.0-py3-none-any.whl"
    (root / "files" / name).write_bytes(wheel)
    urls = {PUBLIC_GH_TASK: "https://raw.githubusercontent.com/matplotlib/matplotlib/f93c0a3d/requirements/testing/all.txt",
            SWE_TASK: "https://raw.githubusercontent.com/django/django/0668164b/tests/requirements/py3.txt"}
    ghraw = {}
    for url in urls.values():
        body = b"pytest\n"
        rel = pymirror.ghraw_relpath(url)
        (root / "ghraw" / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / "ghraw" / rel).write_bytes(body)
        ghraw[url] = {"status": 200, "content_type": "text/plain; charset=utf-8",
                      "sha256": hashlib.sha256(body).hexdigest(), "size": len(body)}
    lock = {"format": 1, "kind": pymirror.KIND, "cutoff": "2026-07-22T13:16:11Z", "python_downloads": {},
            "files": {name: {"project": "d153probe", "version": "1.0", "sha256": hashlib.sha256(wheel).hexdigest(),
                             "size": len(wheel), "requires_python": None, "yanked": False}},
            "ghraw": ghraw, "parser": {"files": []},
            "instances": {task: {"files": [name], "ghraw": [url], "python": []} for task, url in urls.items()}}
    (root / "verify-mirror.lock").write_text(json.dumps(lock))
    return root


def test_public_verify_gets_no_github_raw_proxy_and_offline_keeps_it(tmp_path, restore_signals, monkeypatch):
    """The default mirror path (ModuleMirror over the real pymirror): the
    archive is built in a worker thread, so the backend names the instance
    and the verify sandbox's network. A public verify instance (on the
    approved list and a GitHub raw instance, like matplotlib 20488) gets the
    package index but no proxy or CA variables, which would send its network
    tests to the loopback server; an offline GitHub raw verify keeps them."""
    backend = _backend()
    from d153nel import pymirror

    allowed = json.loads(ALLOWED.read_text())["ids"]
    lock = json.loads((TASK_ROOT / "environment" / "locks" / "verify-mirror.lock").read_text())
    assert PUBLIC_GH_TASK in allowed and lock["instances"][PUBLIC_GH_TASK]["ghraw"]  # the case in the real data
    assert SWE_TASK not in allowed and lock["instances"][SWE_TASK]["ghraw"]
    monkeypatch.setattr(pymirror, "_MIRRORS", {})
    monkeypatch.setenv("D153_MIRROR_WORK", str(tmp_path / "work"))
    mirror_dir = _ghraw_mirror(tmp_path / "mirror", pymirror)
    mgr, fake = make_manager(tmp_path, mirror=backend.ModuleMirror(pymirror, str(mirror_dir)),
                             public_verify_ids=[PUBLIC_GH_TASK])

    async def flow():
        out = {}
        for task in (PUBLIC_GH_TASK, SWE_TASK):
            sandbox = await mgr.acquire(swe_spec("verify", task))
            await sandbox.exec(f"bash /tests/test.sh # {task}")
            out[task] = (sandbox.network, sandbox.env_id, dict(sandbox._extra_env))
            await mgr.release(sandbox)
        return out

    seen = run(flow())
    index = {"PIP_INDEX_URL": "http://127.0.0.1:24690/simple", "UV_DEFAULT_INDEX": "http://127.0.0.1:24690/simple",
             "UV_PYTHON_INSTALL_MIRROR": "http://127.0.0.1:24690/python"}
    network, public_env, extra = seen[PUBLIC_GH_TASK]
    assert network == "public" and extra == index
    network, offline_env, extra = seen[SWE_TASK]
    assert network == "none" and set(extra) == set(index) | GH_PROXY_KEYS
    assert extra["HTTPS_PROXY"] == "http://127.0.0.1:24690"
    assert extra["REQUESTS_CA_BUNDLE"] == "/opt/d153/mirror/tls/ca.pem"
    # What the verifier process saw (the exec argv), not just the attribute.
    for task, env_id, proxied in ((PUBLIC_GH_TASK, public_env, False), (SWE_TASK, offline_env, True)):
        argv = [c for c in fake.calls if c[0] == "exec_start" and c[1][2][-1] == f"bash /tests/test.sh # {task}"]
        assert len(argv) == 1 and argv[0][1][0] == env_id
        assert "PIP_INDEX_URL=http://127.0.0.1:24690/simple" in argv[0][1][2]
        assert any(a.startswith(("HTTPS_PROXY=", "REQUESTS_CA_BUNDLE=")) for a in argv[0][1][2]) is proxied, task
        # Both archives carry the replay material; only the offline verify points at it.
        assert (env_id, "/opt/d153/mirror/tls/ca.pem") in fake.files
    events = {r["task"]: r for r in records(tmp_path, "sandboxes.jsonl") if r.get("event") == "mirror"}
    assert events[PUBLIC_GH_TASK]["network"] == "public" and not set(events[PUBLIC_GH_TASK]["env_keys"]) & GH_PROXY_KEYS
    assert events[SWE_TASK]["network"] == "none" and GH_PROXY_KEYS <= set(events[SWE_TASK]["env_keys"])


def test_a_mirror_that_cannot_take_the_network_fails_the_verify_start(tmp_path, restore_signals):
    """Fail closed: a mirror whose ``verify_env`` has no ``network``
    parameter cannot silently hand a public verify the offline settings."""
    backend = _backend()

    class Old(FakeMirror):
        def verify_env(self, port):
            return {"HTTPS_PROXY": f"http://127.0.0.1:{port}"}

    mgr, fake = make_manager(tmp_path, mirror=Old(tmp_path / "m"), public_verify_ids=[PUBLIC_GH_TASK])
    with pytest.raises(backend.SandboxInfraError, match="verify_env"):
        run(mgr.acquire(swe_spec("verify", PUBLIC_GH_TASK)))
    assert [c[0] for c in fake.calls].count("env_destroy") == 1 and not mgr.live
    assert records(tmp_path, "faults.jsonl")[-1]["kind"] == "start"


def sandbox_env(fake):
    return [c[1][0] for c in fake.calls if c[0] == "exec_start" and "/opt/d153/relayd.py" in c[1][2]][0]


class FakeChannel:
    made = []

    def __init__(self, broker, env_id, exec_id, proxy_url, sid, on_fault=None):
        self.args = (env_id, exec_id, proxy_url, sid)
        self.runs = 0
        self.restarts = 0
        self.closed = False
        self.closed_by_backend = False
        FakeChannel.made.append(self)

    async def close(self):
        self.closed = self.closed_by_backend = True
        return {"calls": 0, "restarts": self.restarts, "transit_p50": None, "transit_p95": None}

    async def run(self):
        self.runs += 1
        if self.runs == 1:
            return  # relayd ended (killed by the agent)
        await asyncio.sleep(3600)

    async def restart(self):
        self.restarts += 1


def test_relay_is_started_on_the_proxy_port_and_restarted(tmp_path, restore_signals):
    backend = _backend()
    from nemo_evaluator.sandbox.base import OutsideEndpoint

    relay_dir = tmp_path / "relay"
    relay_dir.mkdir()
    (relay_dir / "relayd.py").write_text("# relayd\n")
    (relay_dir / "frames.py").write_text("# frames\n")
    (relay_dir / "channel.py").write_text("# channel\n")

    class Module:
        __file__ = str(relay_dir / "channel.py")
        RelayChannel = FakeChannel

    FakeChannel.made.clear()
    mgr, fake = make_manager(tmp_path, relay=True, relay_provider=backend.ModuleRelay(Module))
    sid = "0123456789abcdef"

    async def flow():
        sandbox = await mgr.acquire(swe_spec("agent"), outside_endpoints=[
            OutsideEndpoint(url=f"http://127.0.0.1:41000/s/{sid}", env_var="MODEL_BASE_URL")])
        for _ in range(20):
            await asyncio.sleep(0)
        assert sandbox.resolved_endpoint_url("MODEL_BASE_URL") == f"http://127.0.0.1:41000/s/{sid}"
        await mgr.release(sandbox)
        return sandbox

    sandbox = run(flow())
    relayd = [c for c in fake.calls if c[0] == "exec_start" and "/opt/d153/relayd.py" in c[1][2]]
    assert relayd[0][1][2] == [PY311, "-I", "-S", "/opt/d153/relayd.py", "run", "--port", "41000", "--sid", sid,
                               "--run-dir", "/opt/d153/run"]
    files = {path for (_, path) in fake.files}
    assert {"/opt/d153/relayd.py", "/opt/d153/frames.py"} <= files and "/opt/d153/channel.py" not in files
    channel = FakeChannel.made[0]
    assert channel.args == (sandbox_env(fake), fake.exec_by_request[relayd[0][2]["request_id"]],
                            "http://127.0.0.1:41000", sid)
    assert channel.restarts == 1 and sandbox.relay_restarts == 1 and channel.closed_by_backend


def test_relay_channel_launch_is_used_when_offered(tmp_path, restore_signals):
    backend = _backend()
    from nemo_evaluator.sandbox.base import OutsideEndpoint

    launched = []

    class Launching(FakeChannel):
        @classmethod
        async def launch(cls, broker, env_id, proxy_url, sid, *, install=True, **options):
            launched.append((env_id, proxy_url, sid, sorted(options)))
            return cls(broker, env_id, "x-launched", proxy_url, sid, **options)

        async def wait_ready(self, timeout=60.0):
            return {"pid": 7, "port": 41000}

    class Module:
        __file__ = str(tmp_path / "channel.py")
        RelayChannel = Launching

        @staticmethod
        def relay_files():
            return {"relayd.py": b"#", "frames.py": b"#"}

    FakeChannel.made.clear()
    mgr, fake = make_manager(tmp_path, relay=True, relay_provider=backend.ModuleRelay(Module))

    async def flow():
        sandbox = await mgr.acquire(swe_spec("agent"), outside_endpoints=[
            OutsideEndpoint(url="http://127.0.0.1:41000/s/00112233aabbccdd", env_var="MODEL_BASE_URL")])
        await mgr.release(sandbox)

    run(flow())
    assert launched and launched[0][1:] == ("http://127.0.0.1:41000", "00112233aabbccdd", ["on_fault"])
    assert not any(c[0] == "exec_start" and "/opt/d153/relayd.py" in c[1][2] for c in fake.calls)
    events = [r for r in records(tmp_path, "sandboxes.jsonl") if r.get("event") == "relay"]
    assert events and events[0]["hello"] == {"pid": 7, "port": 41000}
    stops = [r for r in records(tmp_path, "sandboxes.jsonl") if r.get("event") == "stop"]
    assert stops[-1]["relay"]["calls"] == 0


def test_collaborator_signatures_match_when_present():
    """The layer, relay and mirror modules of WP3 to WP5 accept what the
    backend passes (checked only for the modules already in the tree)."""
    import importlib
    import inspect

    found = 0
    for name, function, expected in (
        ("layers", "apply", {"layers_dir", "service", "image_env", "container_env", "cwd"}),
        ("relay.channel", "RelayChannel", set()),
        ("pymirror", "archive_for", set()),
    ):
        try:
            module = importlib.import_module(f"d153nel.{name}")
        except ImportError:
            continue
        found += 1
        params = inspect.signature(getattr(module, function)).parameters
        assert expected <= set(params), (name, sorted(params))
        if name == "relay.channel":
            assert list(params)[:5] == ["broker", "env_id", "exec_id", "proxy_url", "sid"]
            assert "on_fault" in params and hasattr(module.RelayChannel, "launch")
    if not found:
        pytest.skip("no collaborator module in the tree yet")


def test_config_asking_for_a_missing_collaborator_refuses(tmp_path, restore_signals, monkeypatch):
    backend = _backend()

    def missing(name):
        raise ImportError(f"no d153nel.{name}")

    monkeypatch.setattr(backend, "_sibling", missing)
    with pytest.raises(ImportError):
        backend.RsiSandboxManager(2, cfg(tmp_path, layers_dir="/opt/d153/layers"),
                                  broker=make_broker(FakeClient()), mirror=backend.NoMirror())
    with pytest.raises(ValueError, match="layers_dir"):
        backend.RsiSandboxManager(2, cfg(tmp_path), broker=make_broker(FakeClient()), mirror=backend.NoMirror())
    with pytest.raises(ValueError, match="mirror_dir"):
        backend.RsiSandboxManager(2, cfg(tmp_path), broker=make_broker(FakeClient()), layers=backend.NoLayers())


# NEL integration: no subprocess, NEL lifecycles on the fake.


def _mini_seed(tmp_path, task=SWE_TASK):
    _nel()
    from nemo_evaluator.environments.harbor import HarborEnvironment

    dataset = tmp_path / "ds" / "swebench-verified-mini@1.0"
    dataset.mkdir(parents=True)
    with tarfile.open(MINI_TAR) as archive:
        members = [m for m in archive.getmembers() if m.name.split("/", 1)[0] == task]
        archive.extractall(dataset, members=members, filter="data")
    env = HarborEnvironment(dataset)
    return env, run(env.seed(0))


def workspace_handler(fake, env_id, argv, cwd, env, user, timeout):
    command = argv[-1] if argv else ""
    if command.startswith("tar czf /tmp/_ws.tar.gz"):
        fake.files[(env_id, "/tmp/_ws.tar.gz")] = (b"\x1f\x8bWORKSPACE", 0o644)
    return default_handler(fake, env_id, argv, cwd, env, user, timeout)


def test_no_manager_path_spawns_a_process(tmp_path, restore_signals, monkeypatch):
    _nel()
    from nemo_evaluator.sandbox.base import ImageBuildRequest, ImageSpec, OutsideEndpoint
    from nemo_evaluator.sandbox.strategies import pick_lifecycle

    env, seed = _mini_seed(tmp_path)
    mgr, fake = make_manager(tmp_path, fake=FakeClient(workspace_handler))
    spawned = []

    def deny(name):
        def fn(*args, **kwargs):
            spawned.append(name)
            raise AssertionError(f"{name} called")
        return fn

    async def deny_async(*args, **kwargs):
        spawned.append("asyncio.create_subprocess_exec")
        raise AssertionError("create_subprocess_exec called")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", deny_async)
    monkeypatch.setattr(asyncio, "create_subprocess_shell", deny_async)
    monkeypatch.setattr(subprocess, "run", deny("subprocess.run"))
    monkeypatch.setattr(subprocess, "Popen", deny("subprocess.Popen"))
    monkeypatch.setattr(os, "system", deny("os.system"))

    async def flow():
        build = await env.image_build_requests()
        await mgr.provision(build or [ImageBuildRequest(specs=[ImageSpec(image=seed.sandbox_spec.image)])])
        await mgr.pre_pull(await env.sandbox_specs() or [seed.sandbox_spec, seed.verify_sandbox_spec])
        lifecycle = pick_lifecycle(seed, mgr, outside_endpoints=[
            OutsideEndpoint(url="http://127.0.0.1:4000/s/00112233aabbccdd", env_var="MODEL_BASE_URL")])
        agent = await lifecycle.get_agent_sandbox()
        await agent.exec("git status")
        await lifecycle.transition_to_verify("", solver_modified=True)
        verify = await lifecycle.get_verify_sandbox()
        await verify.exec("git diff")
        await lifecycle.teardown()
        await mgr.shutdown()
        return agent, verify

    agent, verify = run(flow())
    mgr._sync_cleanup()
    with pytest.raises(KeyboardInterrupt):
        mgr._signal_handler(signal.SIGTERM, None)
    assert spawned == []
    assert (agent.phase, agent.network, verify.phase, verify.network) == ("agent", "none", "verify", "none")
    # the workspace NEL captured in the agent sandbox is what reached the verify sandbox
    restored = [v for (env_id, path), v in fake.files.items() if path == "/tmp/_ws.tar.gz" and env_id == verify.last_env_id]
    assert restored == [(b"\x1f\x8bWORKSPACE", 0o644)]
    names = fake.names()
    agent_destroy = names.index("env_destroy")
    creates = [i for i, name in enumerate(names) if name == "env_create"]
    assert len(creates) == 2 and creates[0] < agent_destroy < creates[1]  # agent released before verify starts


def test_signal_handler_destroys_live_envs(tmp_path, restore_signals):
    mgr, fake = make_manager(tmp_path, handle_linger_sec=600)

    async def flow():
        await mgr.acquire(swe_spec("agent"))

    run(flow())
    assert len(mgr.live) == 1
    with pytest.raises(KeyboardInterrupt):
        mgr._signal_handler(signal.SIGINT, None)
    assert not mgr.live and all(e["state"] == "removed" for e in fake.envs.values())
    assert not fake.handles


def test_tb_stateful_lifecycle_on_the_fake(tmp_path, restore_signals):
    _nel()
    from nemo_evaluator.sandbox.base import OutsideEndpoint
    from nemo_evaluator.sandbox.strategies import StatefulSandbox

    mgr, fake = make_manager(tmp_path, benchmark="tb", agent_network="public")

    async def flow():
        lifecycle = StatefulSandbox(mgr, tb_spec(), [OutsideEndpoint(url="http://127.0.0.1:4000/s/aa",
                                                                     env_var="MODEL_BASE_URL")])
        agent = await lifecycle.get_agent_sandbox()
        verify = await lifecycle.get_verify_sandbox()
        assert agent is verify
        assert agent.resolved_endpoint_url("MODEL_BASE_URL") == "http://127.0.0.1:4000/s/aa"
        await agent.exec("tmux -V")
        await lifecycle.teardown()

    run(flow())
    create = [c for c in fake.calls if c[0] == "env_create"]
    assert len(create) == 1 and create[0][1][0]["network"] == "public"
    assert create[0][1][0]["services"]["main"]["working_dir"] == "/app"
    tmux = [c for c in fake.calls if c[0] == "exec_start" and c[1][2][-1] == "tmux -V"][0]
    assert tmux[2]["cwd"] == "/app"


# Live: the M1 rig (real broker, E2B).

LIVE = os.environ.get("D153_WP2_LIVE") == "1" and bool(os.environ.get("RSI_SANDBOX_SOCKET"))
live = pytest.mark.skipif(not LIVE, reason="set D153_WP2_LIVE=1 inside a rig job with the broker endpoint")


def _live_manager(tmp_path, **overrides):
    backend = _backend()
    config = cfg(tmp_path, handle_linger_sec=600, **overrides)
    if config["benchmark"] == "tb":
        config.pop("network_allowed_path")
    mgr = backend.RsiSandboxManager(2, config, layers=backend.NoLayers(), mirror=backend.NoMirror())
    return mgr


def _report(name, value):
    out = Path(os.environ.get("D153_WP2_OUT", "/tmp"))
    out.mkdir(parents=True, exist_ok=True)
    (out / f"{name}.json").write_text(json.dumps(value, indent=1, sort_keys=True, default=str))


async def _network_probe(sandbox) -> dict:
    """What the sandbox reaches: a TCP connect (recorded only), an HTTP
    answer and a DNS answer (both must be empty under network none)."""
    tcp = await sandbox.exec("timeout 8 bash -c 'exec 3<>/dev/tcp/1.1.1.1/80' && echo connected || echo refused")
    http = await sandbox.exec(
        "timeout 10 bash -c 'exec 3<>/dev/tcp/1.1.1.1/80 && printf \"GET / HTTP/1.0\\r\\nHost: one.one.one.one"
        "\\r\\n\\r\\n\" >&3 && head -c 4 <&3' 2>/dev/null; true")
    dns = await sandbox.exec("timeout 8 getent hosts example.com 2>/dev/null | head -1; true")
    return {"tcp": tcp.stdout.strip(), "http": http.stdout.strip(), "dns": dns.stdout.strip()}


def _diff_body(text: str) -> list[str]:
    """A unified diff without its ``index`` lines (hash abbreviations vary)."""
    return [line for line in text.splitlines() if not line.startswith("index ")]


@live
def test_live_swe_stateless_lifecycle(tmp_path, restore_signals):
    import re

    from nemo_evaluator.sandbox.base import OutsideEndpoint
    from nemo_evaluator.sandbox.strategies import pick_lifecycle

    env, seed = _mini_seed(tmp_path)
    gold = re.search(r"<< '__SOLUTION__'\n(.*?)\n__SOLUTION__",
                     (Path(seed.metadata["task_dir"]) / "solution" / "solve.sh").read_text(), re.DOTALL).group(1) + "\n"
    (tmp_path / "gold.diff").write_text(gold)
    mgr = _live_manager(tmp_path)
    report = {"task": SWE_TASK}
    sid = uuid.uuid4().hex[:16]

    async def flow():
        lifecycle = pick_lifecycle(seed, mgr, outside_endpoints=[
            OutsideEndpoint(url=f"http://127.0.0.1:4000/s/{sid}", env_var="MODEL_BASE_URL")])
        agent = await lifecycle.get_agent_sandbox()
        report["agent"] = {"network": agent.network, "login_path": agent.login_env.get("PATH"),
                           "shell": agent._shell, "setup_seconds": agent.setup_seconds,
                           "endpoint": agent.resolved_endpoint_url("MODEL_BASE_URL"),
                           "login_keys": sorted(agent.login_env)}
        streams = await agent.exec("echo out-line; echo err-line >&2; exit 3")
        report["streams"] = [streams.stdout, streams.stderr, streams.return_code]
        timed = await agent.exec("sleep 30; echo never", timeout_sec=3)
        report["timeout"] = [timed.stdout, timed.stderr, timed.return_code]
        cwd = await agent.exec("pwd; echo $A; whoami", cwd="/tmp", env={"A": "x y"})
        report["cwd_env"] = cwd.stdout
        su = await agent.exec("whoami", user="nobody")
        report["su"] = [su.stdout, su.stderr, su.return_code]
        big = "printf '%s' '" + "q" * (80 * 1024) + "' | wc -c"
        staged = await agent.exec(big)
        report["staged"] = [staged.stdout.strip(), staged.return_code, agent.counters["staged"]]
        wide = await agent.exec("printf '%s' '" + "\u00e9" * 30000 + "' | wc -c")
        report["wide"] = [wide.stdout.strip(), wide.return_code, agent.counters["staged"]]
        nul = await agent.exec("echo a\x00b")
        report["nul"] = [nul.stdout, nul.stderr, nul.return_code]
        report["exec_server_env"] = (await agent.exec("echo $TB_EXEC_PORT $TB_EXEC_BIND")).stdout
        report["network_probe"] = await _network_probe(agent)
        diag = await agent.exec("readlink -f /bin/sh; grep -rnE 'PS1|SHELL' /etc/profile /etc/profile.d "
                                "/root/.profile /etc/environment 2>/dev/null | head -20")
        report["login_profile_diag"] = diag.stdout
        await agent.upload(tmp_path / "gold.diff", "/tmp/gold.diff")
        applied = await agent.exec("git apply /tmp/gold.diff && git status --short", cwd="/testbed")
        report["gold_apply"] = [applied.return_code, applied.stdout, applied.stderr]
        agent_diff = (await agent.exec("git diff", cwd="/testbed")).stdout
        await lifecycle.transition_to_verify("", solver_modified=True)
        verify = await lifecycle.get_verify_sandbox()
        report["verify"] = {"network": verify.network, "login_path": verify.login_env.get("PATH")}
        diff = await verify.exec("git diff", cwd="/testbed")
        report["verify_diff_equals_agent"] = diff.stdout == agent_diff and bool(agent_diff)
        report["verify_network_probe"] = await _network_probe(verify)
        report["verify_diff_equals_gold"] = _diff_body(diff.stdout) == _diff_body(gold)
        report["verify_diff_head"] = diff.stdout[:400]
        report["verify_diff_files"] = sorted(line.split(" b/", 1)[-1] for line in diff.stdout.splitlines()
                                             if line.startswith("diff --git "))
        handles = len(mgr._handles)
        await lifecycle.teardown()
        await mgr.shutdown()
        report["handles_during"] = handles
        report["handles_after"] = len(mgr._handles)
        report["env_list_after"] = await mgr.broker.call("env_list")
        report["summary"] = mgr.summary()

    try:
        run(flow())
    finally:
        mgr._sync_cleanup()
        _report("live-swe", report)
    assert report["agent"]["network"] == "none" and report["verify"]["network"] == "none"
    assert report["agent"]["login_path"].startswith("/opt/miniconda3/bin")
    assert not {"PS1", "SHELL", "_"} & set(report["agent"]["login_keys"])  # E2B profile exports dropped
    assert {"TB_EXEC_PORT", "TB_EXEC_BIND"} <= set(report["agent"]["login_keys"])
    assert report["agent"]["endpoint"] == f"http://127.0.0.1:4000/s/{sid}"
    assert report["streams"] == ["out-line\n", "err-line\n", 3]
    assert report["timeout"] == ["", "timed out after 3s", 124]
    assert report["cwd_env"] == "/tmp\nx\nroot\n"  # the reference's unquoted export
    assert report["su"][0] == "nobody\n"
    assert report["staged"] == [str(80 * 1024), 0, 1]
    assert report["wide"] == ["60000", 0, 2]  # under 64 KiB as UTF-8, over the JSON control limit
    assert report["nul"] == ["", "embedded null byte", -1]
    assert report["exec_server_env"] == "19542 127.0.0.1\n"
    for probe in (report["network_probe"], report["verify_network_probe"]):
        assert probe["http"] == "" and probe["dns"] == "", probe  # no byte from the internet
    assert report["gold_apply"][0] == 0
    assert report["verify_diff_equals_agent"], report["verify_diff_head"]
    assert report["handles_after"] == 0 and report["summary"]["counters"].get("pulls") == 1
    listed = report["env_list_after"]
    listed = listed.get("envs", listed) if isinstance(listed, dict) else listed
    assert all((e.get("state") if isinstance(e, dict) else None) == "removed" for e in listed), listed


@live
def test_live_tb_stateful_lifecycle(tmp_path, restore_signals):
    from nemo_evaluator.environments.harbor import HarborEnvironment
    from nemo_evaluator.sandbox.base import OutsideEndpoint
    from nemo_evaluator.sandbox.strategies import pick_lifecycle
    from nemo_evaluator.solvers.oracle import OracleSolver

    dataset = tmp_path / "ds" / "terminal-bench__terminal-bench-2-1"
    dataset.mkdir(parents=True)
    with tarfile.open(TB_TAR) as archive:
        members = [m for m in archive.getmembers() if m.name.split("/", 1)[0] == TB_TASK]
        archive.extractall(dataset, members=members, filter="data")
    env = HarborEnvironment(dataset)
    seed = run(env.seed(0))
    mgr = _live_manager(tmp_path, benchmark="tb", agent_network="public", mode="gate-tb21")
    report = {"task": TB_TASK, "trials": []}

    async def trial(oracle: bool):
        sid = uuid.uuid4().hex[:16]
        lifecycle = pick_lifecycle(seed, mgr, outside_endpoints=[
            OutsideEndpoint(url=f"http://127.0.0.1:4000/s/{sid}", env_var="MODEL_BASE_URL")], force_stateful=True)
        sandbox = await lifecycle.get_agent_sandbox()
        entry = {"oracle": oracle, "network": sandbox.network, "shell": sandbox._shell,
                 "login_path": sandbox.login_env.get("PATH"), "setup_seconds": sandbox.setup_seconds,
                 "endpoint": sandbox.resolved_endpoint_url("MODEL_BASE_URL")}
        entry["network_probe"] = await _network_probe(sandbox)
        streams = await sandbox.exec("echo o; echo e >&2")
        entry["streams"] = [streams.stdout, streams.stderr, streams.return_code]
        entry["exec_server_env"] = (await sandbox.exec("echo $TB_EXEC_PORT $TB_EXEC_BIND")).stdout
        if oracle:
            solved = await OracleSolver(timeout=600).solve(seed, sandbox=sandbox)
            entry["solve_error"] = solved.error
        verify = await lifecycle.get_verify_sandbox()
        entry["same_sandbox"] = verify is sandbox
        result = await env.verify("", "", sandbox=verify, **seed.metadata)
        entry["reward"] = result.reward
        entry["test_exit_code"] = result.scoring_details.get("test_exit_code")
        entry["reward_source"] = result.scoring_details.get("reward_source")
        await lifecycle.teardown()
        report["trials"].append(entry)

    async def flow():
        await trial(True)
        await trial(False)
        await mgr.shutdown()
        report["handles_after"] = len(mgr._handles)
        report["env_list_after"] = await mgr.broker.call("env_list")
        report["summary"] = mgr.summary()

    try:
        run(flow())
    finally:
        mgr._sync_cleanup()
        _report("live-tb", report)
    oracle, nop = report["trials"]
    assert oracle["network"] == "public" and oracle["network_probe"]["http"] == "HTTP" and oracle["same_sandbox"]
    assert oracle["streams"] == ["o\n", "e\n", 0]
    assert oracle["exec_server_env"] == "19542 127.0.0.1\n"
    assert oracle["reward"] == 1.0 and nop["reward"] == 0.0
    assert report["handles_after"] == 0


# Work copy only (decision 38, readiness C14): the work block of Work's outside rollouts.

LAYERS_JSON = TASK_ROOT / "environment" / "runtime" / "layers.json"
VENV_TARGET = "/root/.local/share/uv/python/cpython-3.13-linux-x86_64-gnu/bin/python3.13"


def _layer(doc, layer_id):
    return next(layer for layer in doc["layers"] if layer["id"] == layer_id)


def _python_archive(tmp_path, data=b"standalone cpython stand-in"):
    archive = tmp_path / "cpython-3.11.tar.gz"
    archive.write_bytes(data)
    return {"path": str(archive), "sha256": hashlib.sha256(data).hexdigest(), "version": "3.11"}


def test_work_block_is_for_work_swe_configs_only(tmp_path):
    backend = _backend()
    work = {"format": 1, "sandbox_python": {"path": "/opt/d153/sandbox-python/x.tar.gz", "sha256": "0" * 64,
                                            "version": "3.11"},
            "tasks": {SWE_TASK: {"pre_agent": ["git checkout x"], "pre_verify": [], "agent_runtime": "isolated",
                                 "tolerate_image_files": True}}}
    config = backend.BackendConfig.from_dict(cfg(tmp_path, mode="dev", work=work))
    assert config.work == work and config.to_dict()["work"] == work
    assert backend.BackendConfig.from_dict(cfg(tmp_path)).work == {}  # the Judge's configs carry none
    with pytest.raises(ValueError, match="mode dev"):
        backend.BackendConfig.from_dict(cfg(tmp_path, mode="score", work=work))
    with pytest.raises(ValueError, match="mode dev"):
        backend.BackendConfig.from_dict(cfg(tmp_path, mode="dev", benchmark="tb", agent_network="public",
                                            network_allowed_path=None, work=work))
    task = work["tasks"][SWE_TASK]
    for bad, reason in (({**work, "format": 2}, "format"), ({**work, "extra": 1}, "unknown keys"),
                        ({**work, "sandbox_python": {"path": "x", "sha256": "0" * 64, "version": "3.11"}},
                         "sandbox_python"),
                        ({**work, "sandbox_python": {**work["sandbox_python"], "version": "3.12"}}, "sandbox_python"),
                        ({**work, "tasks": {SWE_TASK: {**task, "pre_agent": "git checkout x"}}}, "pre_agent"),
                        ({**work, "tasks": {SWE_TASK: {**task, "pre_verify": [""]}}}, "pre_verify"),
                        ({**work, "tasks": {SWE_TASK: {**task, "agent_runtime": "host"}}}, "agent_runtime"),
                        ({**work, "tasks": {SWE_TASK: {**task, "tolerate_image_files": "yes"}}}, "tolerate"),
                        ({**work, "tasks": {SWE_TASK: {**task, "network": "public"}}}, "unknown keys")):
        with pytest.raises(ValueError, match=reason):
            backend.BackendConfig.from_dict(cfg(tmp_path, mode="dev", work=bad))


def _no_python311(extra=None):
    """A sandbox whose image has no python3.11; the bundled one (and the agent venv's python) answer."""
    backend = _backend()

    def handler(fake, env_id, argv, cwd, env, user, timeout):
        if argv[0] == PY311:
            return "exited", 127, b"", b"sh: /opt/miniconda3/bin/python3.11: not found\n"
        if argv[0] in (backend.WORK_PYTHON, backend.AGENT_VENV_PYTHON) and "-c" in argv:
            return "exited", 0, b"3.11\n" if argv[0] == backend.WORK_PYTHON else b"3.13\n", b""
        if extra is not None:
            answer = extra(fake, env_id, argv, cwd, env, user, timeout)
            if answer is not None:
                return answer
        return default_handler(fake, env_id, argv, cwd, env, user, timeout)

    return handler


def _execs(fake):
    return [c[1][2] for c in fake.calls if c[0] == "exec_start"]


def test_bundled_python_serves_an_image_without_python311(tmp_path, restore_signals):
    backend = _backend()
    python = _python_archive(tmp_path)
    mirror = FakeMirror(tmp_path / "mirror")
    mgr, fake = make_manager(tmp_path, fake=FakeClient(_no_python311()), mirror=mirror, mode="dev",
                             work={"format": 1, "sandbox_python": python})

    async def flow():
        verify = await mgr.acquire(swe_spec("verify"))
        await verify.exec("pip install -e .")
        await mgr.release(verify)

    run(flow())
    files = {path: data for (_, path), (data, _mode) in fake.files.items()}
    assert files["/opt/d153/stage/python311.tar.gz"] == b"standalone cpython stand-in"
    execs = _execs(fake)
    unpack = [a for a in execs if a[:2] == ["/bin/sh", "-c"] and "tar -xzf /opt/d153/stage/python311.tar.gz" in a[2]]
    assert len(unpack) == 1 and "-C /opt/d153/python311 --strip-components=1" in unpack[0][2]
    daemon = [a for a in execs if "/opt/d153/pymirrord.py" in a]
    assert daemon and daemon[0][:3] == [backend.WORK_PYTHON, "-I", "-S"]
    probes = [a for a in execs if a[:4] == [backend.WORK_PYTHON, "-I", "-S", "-c"] and "urllib.request" in a[4]]
    assert len(probes) == 1 and not any(a[0] == PY311 for a in execs[1:])
    events = [r["event"] for r in records(tmp_path, "sandboxes.jsonl")]
    assert "work_python" in events and events.index("work_python") < events.index("mirror")
    # an archive that differs from its pin, and a config without the block (the Judge's behavior), refuse
    bad, _ = make_manager(tmp_path / "bad", fake=FakeClient(_no_python311()), mirror=FakeMirror(tmp_path / "m2"),
                          mode="dev", work={"format": 1, "sandbox_python": {**python, "sha256": "0" * 64}})
    with pytest.raises(backend.SandboxInfraError, match="differs from its pinned sha256"):
        run(bad.acquire(swe_spec("verify")))
    plain, _ = make_manager(tmp_path / "plain", fake=FakeClient(_no_python311()), mirror=FakeMirror(tmp_path / "m3"),
                            mode="dev")
    with pytest.raises(backend.SandboxInfraError, match="V3-OC-10"):
        run(plain.acquire(swe_spec("verify")))


def test_relayd_runs_on_the_bundled_python(tmp_path, restore_signals):
    backend = _backend()
    from nemo_evaluator.sandbox.base import OutsideEndpoint

    launched = []

    class Launching(FakeChannel):
        @classmethod
        async def launch(cls, broker, env_id, proxy_url, sid, *, install=True, **options):
            launched.append(options)
            return cls(broker, env_id, "x-launched", proxy_url, sid, on_fault=options.get("on_fault"))

    class Taking(FakeChannel):
        def __init__(self, broker, env_id, exec_id, proxy_url, sid, on_fault=None, python=None):
            super().__init__(broker, env_id, exec_id, proxy_url, sid, on_fault=on_fault)
            launched.append({"python": python})

    def module(channel):
        class Module:
            __file__ = str(tmp_path / "channel.py")
            RelayChannel = channel

            @staticmethod
            def relay_files():
                return {"relayd.py": b"#", "frames.py": b"#"}

        return Module

    endpoint = [OutsideEndpoint(url="http://127.0.0.1:41000/s/00112233aabbccdd", env_var="MODEL_BASE_URL")]
    python = _python_archive(tmp_path)
    for channel, name in ((Launching, "launch"), (Taking, "taking"), (FakeChannel, "plain")):
        mgr, fake = make_manager(tmp_path / name, fake=FakeClient(_no_python311()), relay=True, mode="dev",
                                 relay_provider=backend.ModuleRelay(module(channel)),
                                 work={"format": 1, "sandbox_python": python})

        async def flow():
            sandbox = await mgr.acquire(swe_spec("agent"), outside_endpoints=endpoint)
            await mgr.release(sandbox)

        if channel is FakeChannel:  # a channel that cannot take the interpreter refuses instead of running PY311
            with pytest.raises(backend.SandboxInfraError, match="cannot run relayd on the sandbox's own python"):
                run(flow())
            continue
        run(flow())
        if channel is Taking:
            relayd = [a for a in _execs(fake) if "/opt/d153/relayd.py" in a]
            assert relayd[0][0] == backend.WORK_PYTHON
    assert [o.get("python") for o in launched] == [backend.WORK_PYTHON, backend.WORK_PYTHON]


def test_task_steps_run_after_the_layers_and_before_nel(tmp_path, restore_signals):
    backend = _backend()
    work = {"format": 1, "tasks": {SWE_TASK: {"pre_agent": ["echo agent one", "echo agent two"],
                                              "pre_verify": ["echo verify"]}}}
    mgr, fake = make_manager(tmp_path, layers=FakeLayers(), mode="dev", work=work)

    async def flow():
        agent = await mgr.acquire(swe_spec("agent"))
        await agent.exec("true")
        await mgr.release(agent)
        verify = await mgr.acquire(swe_spec("verify"))
        await mgr.release(verify)

    run(flow())
    calls = [c for c in fake.calls if c[0] == "exec_start"]
    argvs = [c[1][2] for c in calls]
    steps = [i for i, a in enumerate(argvs) if a[-1].startswith("echo ")]
    assert [argvs[i][-1] for i in steps] == ["echo agent one", "echo agent two", "echo verify"]
    which = next(i for i, a in enumerate(argvs) if a[-1].startswith("IFS=:;"))  # after the layers' login env
    true = next(i for i, a in enumerate(argvs) if a[-1] == "true")
    assert which < steps[0] < steps[1] < true < steps[2]
    first = argvs[steps[0]]
    assert first[:2] == ["/usr/bin/env", "-i"] and first[-3:-1] == ["/usr/bin/bash", "-c"]
    assert "PATH=/root/.local/bin:/opt/miniconda3/bin:/usr/bin:/bin" in first and calls[steps[0]][2]["cwd"] == "/testbed"
    assert [r["key"] for r in records(tmp_path, "sandboxes.jsonl") if r["event"] == "task_steps"] == \
        ["pre_agent", "pre_verify"]

    def missing_branch(fake, env_id, argv, cwd, env, user, timeout):
        if argv[-1] == "echo agent two":
            return "exited", 3, b"", b"d153: the image has no branch x\n"
        return default_handler(fake, env_id, argv, cwd, env, user, timeout)

    failing, fake2 = make_manager(tmp_path / "f", fake=FakeClient(missing_branch), layers=FakeLayers(), mode="dev",
                                  work=work)
    with pytest.raises(backend.SandboxInfraError, match="pre_agent step 2 of 2 failed .*no branch x"):
        run(failing.acquire(swe_spec("agent")))
    assert [c[0] for c in fake2.calls].count("env_destroy") == 1 and not failing.live
    other, fake3 = make_manager(tmp_path / "o", layers=FakeLayers(), mode="dev", work={"format": 1, "tasks": {}})
    run(other.acquire(swe_spec("agent")))
    assert not any(a[-1].startswith("echo ") for a in _execs(fake3))


def test_work_layer_variants_of_the_recorded_document():
    backend = _backend()
    from d153nel import layers as layersmod

    doc = json.loads(LAYERS_JSON.read_text())
    before = json.dumps(doc, sort_keys=True)
    ids = ["l_task_std", "l_agent"]
    recorded = _layer(doc, "l_agent")
    assert backend.work_layers_doc(doc, ids).doc is None  # nothing asked: the recorded document itself
    iso = backend.work_layers_doc(doc, ids, isolated=True)
    agent = _layer(iso.doc, "l_agent")
    shim = agent["recipe"]["shim_command"]
    assert shim.startswith("if false; then :; else   OLD_PY3='' &&") and "no shim needed" not in shim
    assert backend.SHIM_USR_LOCAL not in shim and recorded["recipe"]["shim_marker"] in shim
    assert layersmod.shim_replay(shim, "file:///x/install.sh").count("file:///x/install.sh") == 2
    assert set(recorded["roots"]) - set(agent["roots"]) == set(backend.RELINKED_PYTHONS)
    assert not {e["path"] for e in agent["files"]} & set(backend.RELINKED_PYTHONS)
    assert len(agent["files"]) == len(recorded["files"]) - 2 and iso.venv_python == VENV_TARGET
    assert iso.relink is None and agent["recipe"]["pyc_relink"] == recorded["recipe"]["pyc_relink"]
    assert _layer(iso.doc, "l_task_std") is _layer(doc, "l_task_std")
    assert backend.work_layers_doc(doc, ["l_task_std"], isolated=True).doc is None  # a verify plan has no agent layer
    refs = [layersmod.LayerRef(id=i, kind="l_agent" if i == "l_agent" else "l_task", variant="std", sha256="0" * 64,
                               task="t", phase="agent") for i in ids]
    setup = layersmod.render_setup(iso.doc, refs, payload_sha256="0" * 64)
    assert layersmod.PY311 in setup  # the image's python3.11 still relinks when it has one
    plain = layersmod.render_setup(doc, refs, payload_sha256="0" * 64)
    nor = backend.work_layers_doc(doc, ids, relink=False)
    assert nor.relink == recorded["recipe"]["pyc_relink"] and "pyc_relink" not in _layer(nor.doc, "l_agent")["recipe"]
    without = layersmod.render_setup(nor.doc, refs, payload_sha256="0" * 64)
    assert layersmod.PY311 in plain and layersmod.PY311 not in without
    assert [line for line in plain.splitlines() if layersmod.PY311 not in line] == without.splitlines()
    # the image's own files under the roots: added where the layer has none, a directory keeps its mode
    listing = ("d 700 - /root/.local\nd 755 - /root/.local/pipx\nf 644 12 /root/.local/pipx/x.txt\n"
               "l 777 - /root/.local/pipx/py -> /usr/bin/python3\nf 755 9 /root/.local/bin/uv\nf 600 3 /etc/hosts\n")
    entries = backend.parse_listing(listing)
    tol = backend.work_layers_doc(doc, ["l_task_std"], image_entries=entries)
    task, task_recorded = _layer(tol.doc, "l_task_std"), _layer(doc, "l_task_std")
    by_path = {e["path"]: e for e in task["files"]}
    assert set(by_path) - {e["path"] for e in task_recorded["files"]} == \
        {"/root/.local/pipx", "/root/.local/pipx/x.txt", "/root/.local/pipx/py"}
    assert by_path["/root/.local"]["mode"] == 0o700 and by_path["/root/.local/bin/uv"]["size"] == 43642544
    assert tol.tolerated == {"l_task_std": 4}
    listings = layersmod.expected_listings(task)
    assert b"l 777 - /root/.local/pipx/py -> /usr/bin/python3\n" in listings["l_task_std.meta"]
    assert b"/root/.local/pipx/x.txt" not in listings["l_task_std.sha256"]  # only the layer's files by content
    assert json.dumps(doc, sort_keys=True) == before  # the recorded document is never changed
    changed = json.loads(before)
    _layer(changed, "l_agent")["recipe"]["shim_command"] += " && true; echo again; " + backend.SHIM_TEST
    with pytest.raises(ValueError, match="not the recorded one"):
        backend.work_layers_doc(changed, ids, isolated=True)


def test_image_listing_is_the_layer_checks_format(tmp_path):
    backend = _backend()
    from d153nel import layers as layersmod

    assert layersmod.FIND_PRINTF in backend.IMAGE_LISTING
    entries = [{"type": "d", "mode": 0o755, "path": "/root/.local"},
               {"type": "f", "mode": 0o644, "size": 12, "path": "/root/.local/a b.txt"},
               {"type": "l", "mode": 0o777, "path": "/root/.local/py", "link": "/usr/bin/python3"},
               {"type": "d", "mode": 0o1777, "path": "/root/.local/tmp"}]
    assert backend.parse_listing("".join(layersmod.meta_line(e) + "\n" for e in entries)) == entries
    for line in ("f 644 1 /a\\\\b", "l 777 - /a -> b -> c", "x /a", "f 644 - /a", "d 755 1 /a", "f 644 1 relative"):
        with pytest.raises(ValueError):
            backend.parse_listing(line + "\n")
    probe = subprocess.run(["find", str(tmp_path), "-maxdepth", "0", "-printf", "%m"], capture_output=True, text=True)
    if probe.returncode or not probe.stdout.strip().isdigit():
        pytest.skip("no find with -printf here")
    root = tmp_path / "root"
    (root / "pipx" / "venv").mkdir(parents=True)
    (root / "pipx" / "venv" / "x.txt").write_text("hello\n")
    (root / "pipx" / "py").symlink_to("/usr/bin/python3")
    os.chmod(root / "pipx", 0o700)
    listing = subprocess.run(["/bin/sh", "-c", backend.IMAGE_LISTING, "sh", str(root), str(tmp_path / "absent")],
                             capture_output=True, text=True, check=True).stdout
    got = {e["path"]: e for e in backend.parse_listing(listing)}
    assert got[str(root / "pipx")] == {"type": "d", "mode": 0o700, "path": str(root / "pipx")}
    assert got[str(root / "pipx" / "venv" / "x.txt")]["size"] == 6
    assert got[str(root / "pipx" / "py")]["link"] == "/usr/bin/python3" and len(got) == 5


class WorkLayersModule:
    """A layers module for the Work variants: the recorded document, an apply that keeps what it was given."""

    PYC_RELINK = "print('relinked')\n"

    def __init__(self):
        self.doc = json.loads(LAYERS_JSON.read_text())
        self.applied = []

    def plan(self, task_dir, phase, layers_dir=None):
        ids = ["l_task_std"] + (["l_agent"] if phase == "agent" else [])
        return [SimpleRef(i) for i in ids]

    def load_layers(self, path=None, *, layers_dir=None):
        return self.doc

    async def apply(self, broker, env_id, plan, *, layers_dir=None, service="main", image_env=None,
                    container_env=None, cwd=None, layers=None):
        self.applied.append(layers)

        class Result:
            login_env = {"PATH": "/root/.local/bin:/opt/miniconda3/bin:/usr/bin:/bin", "HOME": "/root"}
            seconds = 1.0

        return Result()


class SimpleRef:
    def __init__(self, layer_id):
        self.id = layer_id

    def __str__(self):
        return self.id


def test_isolated_agent_runtime_and_tolerated_files_in_a_sandbox(tmp_path, restore_signals):
    backend = _backend()
    module = WorkLayersModule()
    listing = b"d 700 - /root/.local\nd 755 - /root/.local/pipx\n"

    def lister(fake, env_id, argv, cwd, env, user, timeout):
        if argv[:3] == ["/bin/sh", "-c", backend.IMAGE_LISTING]:
            assert argv[4:] == ["/logs", "/root/.config/fish/conf.d", "/root/.config/uv", "/root/.local",
                                "/opt/openhands-sdk-venv", "/root/.cache/uv/.lock", "/root/.config/uv/uv-receipt.json",
                                "/root/.local/bin/python3.13", "/root/.local/bin/uv", "/root/.local/bin/uvx",
                                "/root/.local/share"]
            return "exited", 0, listing, b""
        return None

    work = {"format": 1, "sandbox_python": _python_archive(tmp_path),
            "tasks": {SWE_TASK: {"agent_runtime": "isolated", "tolerate_image_files": True}}}
    mgr, fake = make_manager(tmp_path, fake=FakeClient(_no_python311(lister)), mode="dev", work=work,
                             layers=backend.ModuleLayers(module, str(tmp_path / "layers")))

    async def flow():
        agent = await mgr.acquire(swe_spec("agent"))
        await mgr.release(agent)

    run(flow())
    doc = module.applied[0]
    assert doc is not None and _layer(doc, "l_agent")["recipe"]["shim_command"].startswith("if false;")
    assert "pyc_relink" not in _layer(doc, "l_agent")["recipe"]  # the image has no python3.11
    assert {e["path"] for e in _layer(doc, "l_task_std")["files"]} >= {"/root/.local/pipx"}
    files = {path: data for (_, path), (data, _mode) in fake.files.items()}
    assert files["/opt/d153/run/pyc_relink.py"] == module.PYC_RELINK.encode()
    relinked = _layer(module.doc, "l_agent")["recipe"]["pyc_relink"]
    assert files["/opt/d153/run/pyc_relink.lst"].decode().splitlines()[0] == "\t".join(map(str, relinked[0]))
    execs = _execs(fake)
    relink = execs.index([backend.WORK_PYTHON, "-I", "-S", "-B", "/opt/d153/run/pyc_relink.py",
                          "/opt/d153/run/pyc_relink.lst"])
    link = execs.index(["/bin/ln", "-sfn", VENV_TARGET, backend.AGENT_VENV_PYTHON])
    assert relink < link and execs[link + 1][:2] == [backend.AGENT_VENV_PYTHON, "-I"]
    event = [r for r in records(tmp_path, "sandboxes.jsonl") if r["event"] == "work_layers"][0]
    assert event["venv_python"] == VENV_TARGET and event["relink"] and event["tolerated"] == {"l_task_std": 2}
    # an image with python3.11 and nothing of its own under the roots, reference runtime: the recorded document
    module2 = WorkLayersModule()
    plain, fake2 = make_manager(tmp_path / "plain", mode="dev", layers=backend.ModuleLayers(module2, "/x"),
                                fake=FakeClient(lambda *a: (("exited", 0, b"", b"") if a[2][:3] == ["/bin/sh", "-c",
                                                backend.IMAGE_LISTING] else default_handler(*a))),
                                work={"format": 1, "tasks": {SWE_TASK: {"tolerate_image_files": True}}})
    run(plain.acquire(swe_spec("agent")))
    assert module2.applied == [None] and not any("/bin/ln" in a for a in _execs(fake2))
