"""WP-v3-3 (V3_PLAN.md): the d153 broker backed Harbor environment and the Pi relay.

Offline. The broker is ``d153nel.broker.AsyncBroker`` (its real retry policy) over ``FakeClient``,
a stand in of the RSI v2 sandbox client whose sandboxes are in-memory file systems and whose execs
are answered by a small interpreter of the commands the environment sends. Harbor is either a fake
of the Harbor 0.23.0 surface the class uses (always) or the real Harbor 0.23.0 when this
interpreter has it (the image's aes venv does; other Harbor versions are skipped). The Pi relay runs
relayd for real as a local process behind ``test_relay.LocalBroker``, with a scripted model server.
"""
from __future__ import annotations

import abc
import asyncio
import base64
import dataclasses
import enum
import gzip
import hashlib
import importlib.util
import io
import json
import posixpath
import re
import shlex
import sys
import tarfile
import threading
import time
import types
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
TOOLS = ROOT / "environment" / "tools"
sys.path.insert(0, str(TOOLS))
sys.path.insert(0, str(Path(__file__).resolve().parent))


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


H = _load("d153rl_harbor_env_wp3", TOOLS / "rl" / "d153rl" / "harbor_env.py")
M = H.modelrelay
from d153nel.broker import AsyncBroker, BrokerError  # noqa: E402

IMAGE = "gate.example:5000/docker.io/library/task@sha256:" + "a" * 64
IMAGE2 = "gate.example:5000/docker.io/library/other@sha256:" + "b" * 64
NODE, PI = "v22.19.0", "0.80.6"


# == a stand in of the sandbox client =========================================


class WireError(Exception):
    """What the client raises: an error with the broker's code and field."""

    def __init__(self, code: str, field: str | None, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.field = field


@dataclasses.dataclass
class FakeImage:
    env: list = dataclasses.field(default_factory=lambda: ["PATH=/usr/local/bin:/usr/bin:/bin", "FOO=image"])
    workdir: str = "/app"
    facts: dict = dataclasses.field(default_factory=lambda: {
        "bash": "/bin/bash", "cpu.max": "max 100000", "nproc": "48", "glibc": "glibc 2.35", "tar": "1",
        "gzip": "1", "py311": "1"})


class FakeSandbox:
    def __init__(self, env_id: str, spec: dict, image: FakeImage) -> None:
        self.env_id = env_id
        self.spec = spec
        self.image = image
        self.files: dict[str, bytes] = {"/etc/hosts": b"127.0.0.1 localhost\n"}
        self.links: dict[str, str] = {}
        self.dirs: set[str] = {"/", "/etc", "/tmp", image.workdir}
        self.destroyed = False

    def mkdirs(self, path: str) -> None:
        while path not in ("/", ""):
            self.dirs.add(path)
            path = posixpath.dirname(path)


class FakeClient:
    """The client calls the environment makes, answered from memory."""

    def __init__(self, images: dict | None = None, capabilities: dict | None = None) -> None:
        self.images = images or {IMAGE: FakeImage(), IMAGE2: FakeImage()}
        # The broker's answer: the phase's env grant is its ``environments`` table.
        self.caps = capabilities or {"version": 1, "versions": [1, 2], "environments": {
            "backend": "e2b", "network": ["none", "public"], "pull": True,
            "limits": {"cpus_per_container": 4, "memory_mb_per_container": 8192, "disk_mb_per_container": 10240,
                       "max_env_lifetime_sec": 86340, "max_envs_live": 80}}}
        self.sandboxes: dict[str, FakeSandbox] = {}
        self.handles: dict[str, str] = {}
        self.jobs: dict[str, str] = {}
        self.stages: dict[str, bytearray] = {}
        self.execs: dict[str, dict] = {}
        self.calls: list = []
        self.exec_log: list[dict] = []
        self.create_errors: list = []
        self.answered: dict = {}
        self.destroy_errors: list = []
        self.released: list[str] = []
        self.handlers: dict = {}
        self.slow: dict[str, float] = {}       # client method -> real seconds it blocks its thread
        self.poll_block = 0.02                 # real seconds an exec_wait on a running exec blocks
        self.kills: list = []
        self._lock = threading.Lock()

    def _log(self, name: str, *args) -> None:
        with self._lock:
            self.calls.append((name, args))
        if self.slow.get(name):
            time.sleep(self.slow[name])

    def count(self, name: str) -> int:
        return sum(1 for call in self.calls if call[0] == name)

    # Grant and images.

    def capabilities(self):
        self._log("capabilities")
        return json.loads(json.dumps(self.caps))

    def image_pull(self, ref, policy="missing", request_id=None):
        self._log("image_pull", ref)
        if ref not in self.images:
            raise WireError("invalid", "ref", f"unknown image {ref}")
        job = uuid.uuid4().hex
        self.jobs[job] = ref
        return job

    def job_wait(self, job_id, log_offset=0, wait_sec=25):
        self._log("job_wait", job_id)
        ref = self.jobs[job_id]
        handle = "img-" + hashlib.sha256(ref.encode()).hexdigest()[:12]
        self.handles[handle] = ref
        image = self.images[ref]
        return {"state": "succeeded", "log": "", "next_offset": log_offset,
                "result": {"image": {"handle": handle, "workdir": image.workdir, "env_count": len(image.env)}}}

    def image_release(self, image):
        self._log("image_release", image)
        self.released.append(image)
        return {"ok": True}

    # Envs.

    def env_create(self, spec, request_id=None):
        self._log("env_create", spec)
        if request_id in self.answered:   # a replay under the same request id gets the same answer
            answer = self.answered[request_id]
            if isinstance(answer, Exception):
                raise answer
            return answer
        if self.create_errors:
            error = self.create_errors.pop(0)
            if error is not None:
                self.answered[request_id] = error
                raise error
        ref = self.handles[spec["services"]["main"]["image"]]
        env_id = "env-" + uuid.uuid4().hex[:10]
        box = self.sandboxes[env_id] = FakeSandbox(env_id, json.loads(json.dumps(spec)), self.images[ref])
        workdir = spec["services"]["main"].get("working_dir")
        if workdir:
            box.mkdirs(workdir)
        self.answered[request_id] = {"env_id": env_id}
        return {"env_id": env_id}

    def env_start(self, env_id, wait_timeout_sec, request_id=None):
        self._log("env_start", env_id)
        return {"state": "ready"}

    def wait_env(self, env_id, timeout_sec):
        self._log("wait_env", env_id, timeout_sec)
        return {"state": "ready"}

    def env_destroy(self, env_id):
        self._log("env_destroy", env_id)
        if self.destroy_errors:
            raise self.destroy_errors.pop(0)
        box = self.sandboxes.get(env_id)
        if box is None or box.destroyed:
            raise WireError("invalid", "env_id", "unknown env")
        box.destroyed = True
        return {"ok": True}

    def live(self) -> list[str]:
        return [k for k, v in self.sandboxes.items() if not v.destroyed]

    # Execs.

    def exec_start(self, env_id, service, argv, cwd=None, env=None, user=None, timeout_sec=None,
                   merge_stderr=False, request_id=None):
        self._log("exec_start", env_id)
        box = self.sandboxes[env_id]
        if box.destroyed:
            raise WireError("invalid", "env_id", "unknown env")
        size = sum(len(a.encode("utf-8", "surrogateescape")) for a in argv) + sum(
            len(k.encode()) + len(v.encode()) for k, v in (env or {}).items())
        if size > 64 * 1024:
            raise WireError("quota", "argv", "argv over 64 KiB")
        record = {"env_id": env_id, "argv": list(argv), "cwd": cwd, "env": dict(env or {}), "user": user,
                  "timeout": timeout_sec}
        self.exec_log.append(record)
        result = self.respond(box, record)
        exec_id = uuid.uuid4().hex
        self.execs[exec_id] = result
        return exec_id

    def exec_wait(self, exec_id, stdout_offset=0, stderr_offset=0, wait_sec=25, max_bytes=1 << 20):
        result = self.execs[exec_id]
        if result["state"] == "running":   # a long poll: the call holds its thread
            result["until_done"].wait(min(wait_sec, self.poll_block))
        out, err = result["stdout"], result["stderr"]
        o, e = out[stdout_offset:stdout_offset + max_bytes], err[stderr_offset:stderr_offset + max_bytes]
        return {"state": result["state"], "exit_code": result["exit_code"], "reason": result.get("reason"),
                "stdout_b64": base64.b64encode(o).decode(), "stderr_b64": base64.b64encode(e).decode(),
                "stdout_offset": stdout_offset + len(o), "stderr_offset": stderr_offset + len(e),
                "stdout_total": len(out), "stderr_total": len(err), "truncated": False}

    def exec_kill(self, exec_id, signal="TERM", scope="group"):
        self._log("exec_kill", exec_id, signal, scope)
        self.kills.append((exec_id, signal, scope))
        result = self.execs[exec_id]
        if result["state"] == "running":
            result.update(state="killed", exit_code=137, reason="signal")
            result["until_done"].set()
        return {"ok": True}

    def finish_running(self) -> None:
        for result in self.execs.values():
            if result["state"] == "running":
                result.update(state="exited", exit_code=0)
                result["until_done"].set()

    def respond(self, box: FakeSandbox, record: dict) -> dict:
        argv = record["argv"]

        def done(stdout=b"", stderr=b"", code=0, state="exited"):
            return {"state": state, "exit_code": code, "stdout": stdout, "stderr": stderr}

        if argv[:2] == ["/bin/sh", "-c"] and argv[2] == H.PROBE_SCRIPT:
            head = "".join(f"{k}={v}\n" for k, v in box.image.facts.items())
            env = [*box.image.env, "SHLVL=1", "PWD=/"]
            return done(head.encode() + b"\x01D153E\x01" + b"\0".join(e.encode() for e in env) + b"\0")
        if argv[:2] == ["/bin/sh", "-c"] and argv[2] == H.STAGED_WRAPPER:
            path, shell = argv[4], argv[5]
            command = box.files.pop(path).decode("utf-8", "surrogateescape")
            return self.respond(box, {**record, "argv": [shell, "-c", command], "staged": True})
        if argv[0] == "readlink":
            target = box.links.get(argv[-1])
            return done((target + "\n").encode()) if target else done(code=1)
        command = argv[2] if len(argv) > 2 and argv[1] == "-c" else " ".join(argv)
        if command in self.handlers:
            answer = self.handlers[command]
            return answer(box, record) if callable(answer) else answer
        match = re.match(r"tar -xzf (\S+) -C / --no-same-owner", command)
        if match:
            data = box.files.pop(shlex.split(match.group(1))[0])
            self._untar(box, "/", gzip.decompress(data))
            return done()
        if "node --version && pi --version" in command:
            if "/opt/node/bin/node" in box.files:
                return done(f"{NODE}\n{PI}\n".encode())
            return done(stderr=b"node: not found", code=127)
        if command.endswith(">> /etc/hosts"):
            lines = shlex.split(command[len("printf '%s\\n' "):-len(" >> /etc/hosts")])
            box.files["/etc/hosts"] += ("\n".join(lines) + "\n").encode()
            return done()
        if command.startswith("echo "):
            return done((command[5:] + "\n").encode())
        if command == "env":
            return done("".join(f"{k}={v}\n" for k, v in record["env"].items()).encode())
        if command == "pwd":
            return done((record["cwd"] + "\n").encode())
        if command.startswith("exit "):
            return done(code=int(command[5:]))
        if command == "sleep 9999":
            return {"state": "timed_out", "exit_code": 143, "stdout": b"", "stderr": b""}
        if command == "hang":   # runs until killed or finish_running
            return {"state": "running", "exit_code": None, "stdout": b"", "stderr": b"",
                    "until_done": threading.Event()}
        if command == "vanish":
            return {"state": "lost", "exit_code": None, "stdout": b"", "stderr": b"", "reason": "sandbox_gone"}
        return done()

    # Files.

    def stage_put(self, data, stage_id=None, offset=0, final=False, sha256=None, request_id=None):
        stage_id = stage_id or uuid.uuid4().hex
        buffer = self.stages.setdefault(stage_id, bytearray())
        assert offset == len(buffer)
        buffer += data
        if final:
            assert hashlib.sha256(bytes(buffer)).hexdigest() == sha256
        return {"stage_id": stage_id}

    def upload_stage(self, source):
        data = source if isinstance(source, (bytes, bytearray)) else source.read()
        stage_id = uuid.uuid4().hex
        self.stages[stage_id] = bytearray(data)
        return {"stage_id": stage_id}

    def copy_in(self, env_id, service, dest_dir, stage_id, request_id=None):
        self._log("copy_in", env_id, dest_dir)
        box = self.sandboxes[env_id]
        self._untar(box, dest_dir, bytes(self.stages.pop(stage_id)))
        return {"ok": True}

    def _untar(self, box: FakeSandbox, dest: str, data: bytes) -> None:
        box.mkdirs(dest)
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as archive:
            for member in archive.getmembers():
                path = posixpath.normpath(posixpath.join(dest, member.name))
                assert path.startswith("/") and ".." not in path.split("/")
                if member.isdir():
                    box.mkdirs(path)
                elif member.issym():
                    box.mkdirs(posixpath.dirname(path))
                    box.links[path] = member.linkname
                else:
                    box.mkdirs(posixpath.dirname(path))
                    box.files[path] = archive.extractfile(member).read()

    def copy_out(self, env_id, service, path, max_bytes, exclude=()):
        box = self.sandboxes[env_id]
        path = posixpath.normpath(path)
        parent, name = posixpath.split(path)
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w", format=tarfile.PAX_FORMAT) as archive:
            def add_file(full: str, arc: str) -> None:
                if full in box.links:
                    info = tarfile.TarInfo(arc)
                    info.type, info.linkname = tarfile.SYMTYPE, box.links[full]
                    archive.addfile(info)
                    return
                data = box.files[full]
                info = tarfile.TarInfo(arc)
                info.size = len(data)
                archive.addfile(info, io.BytesIO(data))

            if path in box.files or path in box.links:
                add_file(path, f"./{name}")
            elif path in box.dirs:
                info = tarfile.TarInfo(f"./{name}")
                info.type = tarfile.DIRTYPE
                archive.addfile(info)
                for full in sorted(set(box.files) | set(box.links)):
                    if full.startswith(path + "/"):
                        add_file(full, f"./{name}/{full[len(path) + 1:]}")
            else:
                raise WireError("invalid", "path", f"{path} does not exist")
        stage_id = uuid.uuid4().hex
        self.stages[stage_id] = bytearray(buffer.getvalue())
        return {"stage_id": stage_id}

    def stage_get(self, stage_id, offset=0, length=16 << 20):
        return bytes(self.stages[stage_id][offset:offset + length])


class FakeChannel:
    """What the environment needs of a relay channel."""

    def __init__(self, args, options) -> None:
        self.args = args
        self.options = options
        self.closed = False
        self.ready = asyncio.Event()
        self.ready.set()
        self._done = asyncio.Event()

    async def wait_ready(self, timeout):
        await asyncio.wait_for(self.ready.wait(), timeout)
        return {"pid": 7}

    async def run(self):
        await self._done.wait()
        return {}

    async def restart(self):
        pass

    async def close(self):
        self.closed = True
        self._done.set()
        return {"calls": 0}


class Launcher:
    def __init__(self) -> None:
        self.channels: list[FakeChannel] = []

    async def __call__(self, *args, **options):
        channel = FakeChannel(args, options)
        self.channels.append(channel)
        return channel


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


def pi_layer(tmp_path: Path, *, node: str = NODE, pi: str = PI) -> Path:
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w", format=tarfile.PAX_FORMAT) as archive:
        for name, data in (("opt/node/bin/node", b"\x7fELF node"), ("opt/node/bin/pi", b"#!pi")):
            info = tarfile.TarInfo(name)
            info.size, info.mode = len(data), 0o755
            archive.addfile(info, io.BytesIO(data))
    data = gzip.compress(raw.getvalue(), mtime=0)
    layer = tmp_path / "pi-layer" / "pi-layer.tar.gz"
    layer.parent.mkdir(parents=True, exist_ok=True)
    layer.write_bytes(data)
    record = {"format": 1, "archive": "pi-layer.tar.gz", "sha256": hashlib.sha256(data).hexdigest(),
              "size": len(data), "root": "/opt/node", "node": node, "pi": pi}
    (layer.parent / "pi-layer.json").write_text(json.dumps(record))
    return layer


def settings(**values) -> "H.EnvSettings":
    base = {"handle_linger_sec": 0, "pi_layer": None}
    base.update(values)
    return H.EnvSettings.from_mapping(base).validate()


def make(client: FakeClient, conf, *, role="agent", network="none", image=IMAGE, workdir=None, clock=None,
         launcher=None, handles=None):
    clock = clock or Clock()
    broker = AsyncBroker(client, threads=8, sleep=clock.sleep, clock=clock)
    sandbox = H.BrokerSandbox(broker, conf, image=image, network=network, role=role, workdir=workdir,
                              handles=handles or H.Handles(), relay_launcher=launcher or Launcher(),
                              sleep=clock.sleep, clock=clock)
    return sandbox, broker


@pytest.fixture(autouse=True)
def _fresh_state():
    H._CAPABILITIES.clear()
    H.HANDLES.clear()
    yield
    H._CAPABILITIES.clear()
    H.HANDLES.clear()
    H.set_broker(None)


def run(coro):
    return asyncio.run(coro)


# == settings, shape, grant, refusals =========================================


def test_settings_merge_file_and_kwargs_and_refuse_unknowns(tmp_path, monkeypatch):
    path = tmp_path / "d153-env.json"
    path.write_text(json.dumps({"model_url": "http://127.0.0.1:30000/v1", "relay_port": 25000,
                                "blocked_hosts": ["example.org"]}))
    monkeypatch.setenv(H.CONFIG_ENV, str(path))
    conf = H.EnvSettings.load(spec={"relay_port": 25001}, lifetime="7200")
    assert conf.model_url == "http://127.0.0.1:30000/v1" and conf.relay_port == 25001
    assert conf.lifetime_sec == 7200.0 and conf.blocked_hosts == ("example.org",) and conf.network == "none"
    assert conf.shape == H.Shape(4, 8192, 10240) == H.CEILING
    assert H.pi_base_url(conf) == "http://127.0.0.1:25001/s/d153/v1"
    for bad, message in (({"nope": 1}, "unknown keys"), ({"network": "public"}, "network must be"),
                         ({"relay_sid": "D153"}, "lowercase hex"), ({"model_url": "https://h:1/v1"}, "http://"),
                         ({"relay_port": 80}, "1024..65535"), ({"blocked_hosts": ["a b"]}, "not a host"),
                         ({"cpus": 0}, "positive integer"), ({"image_env": ["noequals"]}, "NAME=value")):
        with pytest.raises(ValueError, match=message):
            H.EnvSettings.load(spec=bad, environ={})
    with pytest.raises(H.ShapeRefused, match="exceeds the provider ceiling"):
        H.EnvSettings.load(spec={"cpus": 8}, environ={})
    with pytest.raises(H.ShapeRefused, match="exceeds the provider ceiling"):
        H.EnvSettings.load(spec={"disk_mb": 20480}, environ={})


def test_shape_is_checked_before_any_create_and_rounds_like_the_provider():
    conf = settings()
    assert H.check_shape((None, None, None), conf) == (H.CEILING, [])
    assert H.check_shape((2, 7000, 9000), conf) == (H.CEILING, [])   # rounds to 1 GiB units, within
    for request, word in (((5, None, None), "cpus 5"), ((None, 8193, None), "memory_mb 8193"),
                          ((None, None, 20480), "storage_mb 20480")):
        with pytest.raises(H.ShapeRefused, match=word):
            H.check_shape(request, conf)
    shape, clamped = H.check_shape((8, 16384, 20480), settings(oversize="clamp"))
    assert shape == H.CEILING and len(clamped) == 3


def test_grant_problems_and_capacity_kinds():
    conf = settings()
    answer = FakeClient().caps
    caps = H.env_grant(answer)
    assert caps is answer["environments"] and H.env_grant({"version": 1, "grant": None}) is None
    assert H.grant_problems(caps, conf, "none") == []
    assert H.grant_problems(H.env_grant(caps), conf, "none") == ["the broker offers no env grant to this phase"]
    assert "not granted" in H.grant_problems({**caps, "network": ["none"]}, conf, "public")[0]
    small = {**caps, "limits": {**caps["limits"], "disk_mb_per_container": 4096}}
    assert "disk_mb 10240 exceeds the grant's 4096" in H.grant_problems(small, conf, "none")[0]
    assert H.grant_problems(None, conf, "none")
    typed = BrokerError("env_create: quota (provider_capacity): at capacity", code="quota", field="provider_capacity")
    rolled = BrokerError("env_create: infrastructure (spec): the Engine refused the env; it was rolled back, "
                         "nothing remains", code="infrastructure", field="spec")
    live = BrokerError("x", code="quota", field="max_envs_live")
    other = BrokerError("x", code="infrastructure", field="spec")
    assert [H.is_capacity_refusal(e) for e in (typed, rolled, live, other)] == ["provider_capacity", "refused",
                                                                                  None, None]


def test_probe_reads_cpu_max_of_the_execs_own_cgroup_and_its_ancestors():
    # An E2B VM (MEASURED 2026-11-07): the exec runs in /user, whose cpu.max is "max"; the root has none.
    facts, env = H.parse_probe(b"bash=/bin/bash\ncpu.max=max 100000 /user\nnproc=4\n\x01D153E\x01A=1\0")
    assert facts["cpu.max"] == "max 100000 /user" and env == {"A": "1"}
    assert H.cgroup_cpus(facts) is None and H.cpu_count(facts, 4) == (4, "shape")
    # A container's limit set on an ancestor: the tightest of the chain counts.
    facts, _ = H.parse_probe(b"cpu.max=max 100000 /a/b\ncpu.max=300000 100000 /a\ncpu.max=800000 100000 /\n"
                             b"nproc=48\n\x01D153E\x01")
    assert facts["cpu.max"] == "300000 100000 /a" and H.cpu_count(facts, 4) == (3, "cgroup")
    # The probe itself runs under a POSIX shell here and prints what parse_probe reads.
    import subprocess

    out = subprocess.run(["/bin/sh", "-c", H.PROBE_SCRIPT], capture_output=True, timeout=60, check=True).stdout
    facts, env = H.parse_probe(out)
    assert int(facts["nproc"]) >= 1 and "PATH" in env
    if Path("/sys/fs/cgroup/cgroup.controllers").exists() and "cpu.max" in facts:
        assert len(facts["cpu.max"].split()) == 3


def test_cpu_count_takes_the_smallest_bound():
    assert H.cpu_count({"cpu.max": "max 100000", "nproc": "48"}, 4) == (4, "shape")
    assert H.cpu_count({"cpu.max": "200000 100000", "nproc": "48"}, 4) == (2, "cgroup")
    assert H.cpu_count({"cfs": "150000 100000", "nproc": "48"}, 4) == (2, "cgroup")
    assert H.cpu_count({"cfs": "-1 100000", "nproc": "3"}, 4) == (3, "nproc")
    assert H.cpu_count({"nproc": "junk"}, 4) == (4, "shape")
    assert H.cpu_environment(4) == {"OMP_NUM_THREADS": "4", "PYTHON_CPU_COUNT": "4", "PYTEST_XDIST_AUTO_NUM_WORKERS": "4"}
    assert H.libc_problem({"musl": "1"}) and H.libc_problem({"glibc": "glibc 2.27"})
    assert H.libc_problem({"glibc": "glibc 2.28"}) is None and H.libc_problem({}) is None


def test_network_choice():
    work, judge = settings(), settings(network="task")
    assert H.network_for(work, ["public"]) == ("none", "the task declares ['public']; Work's sandboxes run with "
                                                        "network none")
    assert H.network_for(work, ["no-network"]) == ("none", None)
    assert H.network_for(judge, ["public", "public"]) == ("public", None)
    assert H.network_for(judge, ["no-network"]) == ("none", None)
    with pytest.raises(H.NetworkRefused, match="allowlists"):
        H.network_for(judge, ["allowlist"])
    with pytest.raises(H.NetworkRefused, match="one network"):
        H.network_for(judge, ["no-network", "public"])
    assert H.role_of("task__abc__env") == "agent" and H.role_of("task__abc__verifier__grade") == "verifier"


# == the sandbox core ==========================================================


def test_start_exec_and_stop_carry_env_workdir_cpus_and_destroy(tmp_path):
    client = FakeClient()
    launcher = Launcher()
    conf = settings(model_url="http://127.0.0.1:30000/v1", pi_layer=str(pi_layer(tmp_path)))
    box, broker = make(client, conf, launcher=launcher)

    async def main():
        await box.start()
        echoed = await box.exec("env", env={"FOO": "harbor", "OMP_NUM_THREADS": "1"})
        default = await box.exec("env")
        where = await box.exec("pwd", cwd="/srv")
        here = await box.exec("pwd")
        await box.destroy()
        await box.destroy()
        return echoed, default, where, here

    echoed, default, where, here = run(main())
    spec = client.calls[[c[0] for c in client.calls].index("env_create")][1][0]
    assert spec["network"] == "none" and spec["disk_mb"] == 10240
    assert spec["services"]["main"]["cpus"] == 4 and spec["services"]["main"]["memory_mb"] == 8192
    assert spec["lifetime_sec"] == 21600.0
    env = dict(line.split("=", 1) for line in default.stdout.splitlines())
    assert env["FOO"] == "image" and env["PATH"] == "/usr/local/bin:/usr/bin:/bin"
    assert {env[v] for v in H.CPU_VARS} == {"4"} and "SHLVL" not in env and "PWD" not in env
    env = dict(line.split("=", 1) for line in echoed.stdout.splitlines())
    assert env["FOO"] == "harbor" and env["OMP_NUM_THREADS"] == "1"   # Harbor's own wins
    assert where.stdout == "/srv\n" and here.stdout == "/app\n"        # the image's WorkingDir by default
    runs = [r for r in client.exec_log if r["argv"][-1] in ("env", "pwd")]
    assert all(r["argv"][0] == "/bin/bash" and r["argv"][1] == "-c" for r in runs)
    assert box.cpus == 4 and box.cpus_source == "shape"
    # Pi layer unpacked from the pinned archive and checked; relay launched for the model route
    sandbox = next(iter(client.sandboxes.values()))
    assert "/opt/node/bin/node" in sandbox.files and not any(p.startswith(H.STAGE_DIR) for p in sandbox.files)
    [channel] = launcher.channels
    route = channel.args[2]
    assert route.proxy_url == "http://127.0.0.1:30000" and route.path == "/v1"
    assert channel.options["python"] == H.PY311 and channel.options["port"] == 24680
    assert channel.options["sid"] == "d153" and channel.options["relayd"] == H.RELAYD
    assert box.agent_base_url == "http://127.0.0.1:24680/s/d153/v1"
    # stopped: the env destroyed once, the relay closed, the handle released (no linger)
    assert client.count("env_destroy") == 1 and channel.closed and client.live() == []
    assert client.released == ["img-" + hashlib.sha256(IMAGE.encode()).hexdigest()[:12]]
    kinds = [e["kind"] for e in box.events]
    assert kinds[:3] == ["pull", "ready", "probe"] and "pi_layer" in kinds and kinds[-2:] == ["destroyed", "stop"]


def test_pinned_image_env_and_workdir_override_and_task_workdir_is_made():
    client = FakeClient()
    conf = settings(image_env=["FOO=pinned", "BAR=1"], image_workdir="/pinned")
    box, _ = make(client, conf, role="verifier", workdir="/task")

    async def main():
        await box.start()
        out = await box.exec("env")
        cwd = await box.exec("pwd")
        await box.destroy()
        return out, cwd

    out, cwd = run(main())
    env = dict(line.split("=", 1) for line in out.stdout.splitlines())
    assert env["FOO"] == "pinned" and env["BAR"] == "1" and cwd.stdout == "/task\n"
    probe = next(e for e in box.events if e["kind"] == "probe")
    assert probe["image_env_mismatch"] == ["BAR", "FOO"]
    spec = client.calls[[c[0] for c in client.calls].index("env_create")][1][0]
    assert spec["services"]["main"]["working_dir"] == "/task"


def test_cgroup_limit_sets_the_cpu_variables():
    client = FakeClient()
    client.images[IMAGE].facts["cpu.max"] = "200000 100000"
    box, _ = make(client, settings(), role="verifier")

    async def main():
        await box.start()
        out = await box.exec("env")
        await box.destroy()
        return out

    env = dict(line.split("=", 1) for line in run(main()).stdout.splitlines())
    assert {env[v] for v in H.CPU_VARS} == {"2"} and box.cpus_source == "cgroup"


def test_provider_capacity_is_waited_on_with_backoff_then_created():
    client = FakeClient()
    typed = WireError("quota", "provider_capacity", "the env provider is at capacity")
    rolled = WireError("infrastructure", "spec", "the Engine refused the env; it was rolled back, nothing remains")
    client.create_errors = [typed, rolled, typed]
    clock = Clock()
    box, _ = make(client, settings(), role="verifier", clock=clock)

    async def main():
        await box.start()
        await box.destroy()

    run(main())
    assert box.counters["capacity_waits"] == 3
    waits = [e["wait"] for e in box.events if e["kind"] == "capacity_wait"]
    assert waits == [5.0, 10.0, 20.0]
    assert [e["refusal"] for e in box.events if e["kind"] == "capacity_wait"] == ["provider_capacity", "refused",
                                                                                   "provider_capacity"]
    assert client.live() == []


def test_capacity_wait_is_bounded():
    client = FakeClient()
    client.create_errors = [WireError("quota", "provider_capacity", "at capacity")] * 50
    clock = Clock()
    box, _ = make(client, settings(capacity_wait_sec=40.0), role="verifier", clock=clock)
    with pytest.raises(H.CapacityTimeout, match="no capacity for 40 s"):
        run(box.start())
    assert [e["wait"] for e in box.events if e["kind"] == "capacity_wait"] == [5.0, 10.0, 20.0]
    assert box.stopped and client.released   # the pulled handle is released on the failed start


def test_live_quota_waits_here_and_other_refusals_raise():
    client = FakeClient()
    client.create_errors = [WireError("quota", "max_envs_live", "live cap")]
    box, broker = make(client, settings(), role="verifier")

    async def main():
        await box.start()
        await box.destroy()

    run(main())
    assert box.counters["quota_waits"] == 1 and client.count("env_create") == 2
    assert [e["field"] for e in box.events if e["kind"] == "quota_wait"] == ["max_envs_live"]
    client = FakeClient()
    client.create_errors = [WireError("quota", "max_envs_live", "live cap")] * 50
    box, _ = make(client, settings(quota_wait_sec=10.0), role="verifier")
    with pytest.raises(H.CapacityTimeout, match="live limit max_envs_live left no room for 10 s"):
        run(box.start())
    assert [e["wait"] for e in box.events if e["kind"] == "quota_wait"] == [1.0, 2.0, 4.0]
    client = FakeClient()
    client.create_errors = [WireError("permission", "spec.network", "network mode not granted to phase")]
    box, _ = make(client, settings(), role="verifier")
    with pytest.raises(BrokerError, match="permission"):
        run(box.start())
    assert client.count("env_create") == 1 and box.stopped


def test_grant_is_checked_before_any_pull_or_create():
    client = FakeClient()
    client.caps["environments"]["network"] = ["none"]
    box, _ = make(client, settings(network="task"), network="public", role="verifier")
    with pytest.raises(H.ShapeRefused, match="network 'public' is not granted"):
        run(box.start())
    assert client.count("image_pull") == 0 and client.count("env_create") == 0
    client = FakeClient()
    client.caps["environments"]["limits"]["cpus_per_container"] = 2
    box, _ = make(client, settings(), role="verifier")
    with pytest.raises(H.ShapeRefused, match="cpus 4 exceeds the grant's 2"):
        run(box.start())
    assert client.count("env_create") == 0


def test_long_and_non_utf8_commands_are_staged_and_timeouts_raise():
    client = FakeClient()
    box, _ = make(client, settings(), role="verifier")
    long_text = "x" * 70_000

    async def main():
        await box.start()
        staged = await box.exec(f"echo {long_text}")
        with pytest.raises(RuntimeError, match="timed out after 5 seconds"):
            await box.exec("sleep 9999", timeout_sec=4.2)
        with pytest.raises(H.ExecLost, match="sandbox is gone"):
            await box.exec("vanish")
        code = await box.exec("exit 3")
        await box.destroy()
        with pytest.raises(H.D153EnvError, match="not running"):
            await box.exec("echo late")
        return staged, code

    staged, code = run(main())
    assert staged.stdout == long_text + "\n" and box.counters["staged"] == 1 and code.return_code == 3
    timed = next(r for r in client.exec_log if r["argv"][-1] == "sleep 9999")
    assert timed["timeout"] == 5


def test_files_round_trip_through_copy_in_and_copy_out(tmp_path):
    client = FakeClient()
    box, _ = make(client, settings(), role="verifier")
    source = tmp_path / "tests"
    (source / "sub").mkdir(parents=True)
    (source / "test.sh").write_text("#!/bin/sh\necho ok\n")
    (source / "test.sh").chmod(0o755)
    (source / "sub" / "data.txt").write_text("data")
    single = tmp_path / "one.txt"
    single.write_text("one")

    async def main():
        await box.start()
        await box.upload_dir(source, "/tests")
        await box.upload_file(single, "/logs/agent/one.txt")
        await box.download_file("/logs/agent/one.txt", tmp_path / "back" / "one.txt")
        await box.download_dir("/tests", tmp_path / "back" / "tests")
        sandbox = client.sandboxes[box.env_id]
        sandbox.links["/logs/link"] = "/logs/agent/one.txt"
        await box.download_file("/logs/link", tmp_path / "back" / "via-link.txt")
        with pytest.raises(FileNotFoundError):
            await box.download_file("/nope", tmp_path / "back" / "nope")
        with pytest.raises(ValueError, match="cannot upload a directory onto"):
            await box.upload_dir(source, "/")
        await box.destroy()

    run(main())
    back = tmp_path / "back"
    assert (back / "one.txt").read_text() == "one" and (back / "via-link.txt").read_text() == "one"
    assert (back / "tests" / "test.sh").read_text() == "#!/bin/sh\necho ok\n"
    assert (back / "tests" / "sub" / "data.txt").read_text() == "data"


def test_unsafe_copy_out_members_are_refused(tmp_path):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        info = tarfile.TarInfo("./d/../../escape")
        info.size = 1
        archive.addfile(info, io.BytesIO(b"x"))
    buffer.seek(0)
    with tarfile.open(fileobj=buffer, mode="r:") as archive:
        with pytest.raises(ValueError, match="unsafe archive member"):
            H.extract_below(archive, tmp_path / "out")


def test_pi_layer_is_refused_on_an_image_its_node_cannot_run_on(tmp_path):
    layer = pi_layer(tmp_path)
    for facts, word in (({"musl": "1"}, "musl"), ({"glibc": "glibc 2.17"}, "glibc 2.17")):
        client = FakeClient()
        client.images[IMAGE].facts.update(facts)
        box, _ = make(client, settings(pi_layer=str(layer)))
        with pytest.raises(H.LayerRefused, match=word):
            run(box.start())
        assert client.count("copy_in") == 0 and client.live() == []   # refused before any upload, destroyed
    client = FakeClient()
    client.handlers["PATH=/opt/node/bin:$PATH; node --version && pi --version"] = {
        "state": "exited", "exit_code": 0, "stdout": b"v18.0.0\n0.80.6\n", "stderr": b""}
    box, _ = make(client, settings(pi_layer=str(layer)))
    with pytest.raises(H.LayerRefused, match="does not run in this image"):
        run(box.start())


def test_pi_layer_archive_is_checked_against_its_record(tmp_path):
    layer = pi_layer(tmp_path)
    record = json.loads((layer.parent / "pi-layer.json").read_text())
    record["sha256"] = "0" * 64
    (layer.parent / "pi-layer.json").write_text(json.dumps(record))
    box, _ = make(FakeClient(), settings(pi_layer=str(layer)))
    with pytest.raises(H.D153EnvError, match="sha256"):
        run(box.start())
    box, _ = make(FakeClient(), settings(pi_layer=str(tmp_path / "missing.tar.gz")))
    with pytest.raises(H.D153EnvError, match="missing"):
        run(box.start())


def test_pi_layer_without_gzip_goes_in_as_a_plain_tar(tmp_path):
    client = FakeClient()
    del client.images[IMAGE].facts["gzip"]
    box, _ = make(client, settings(pi_layer=str(pi_layer(tmp_path))))

    async def main():
        await box.start()
        await box.destroy()

    run(main())
    assert ("copy_in" in [c[0] for c in client.calls]) and any(c[0] == "copy_in" and c[1][1] == "/"
                                                               for c in client.calls)


def test_relay_needs_a_python_and_the_verifier_gets_neither_layer_nor_relay(tmp_path, monkeypatch):
    client = FakeClient()
    del client.images[IMAGE].facts["py311"]
    monkeypatch.setenv(H.SANDBOX_PYTHON_ENV, str(tmp_path / "absent.tar.gz"))
    box, _ = make(client, settings(model_url="http://127.0.0.1:30000/v1"))
    with pytest.raises(H.D153EnvError, match="absent.tar.gz is missing|no sandbox_python pin"):
        run(box.start())
    assert client.live() == []
    client = FakeClient()
    launcher = Launcher()
    box, _ = make(client, settings(model_url="http://127.0.0.1:30000/v1", pi_layer=str(pi_layer(tmp_path))),
                  role="verifier", launcher=launcher)

    async def main():
        await box.start()
        await box.destroy()

    run(main())
    assert launcher.channels == [] and "/opt/node/bin/node" not in next(iter(client.sandboxes.values())).files


def test_bundled_python_is_unpacked_when_the_image_has_none(tmp_path, monkeypatch):
    archive = tmp_path / "cpython.tar.gz"
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w") as tar:
        info = tarfile.TarInfo("python/bin/python3.11")
        info.size = 2
        tar.addfile(info, io.BytesIO(b"py"))
    archive.write_bytes(gzip.compress(raw.getvalue()))
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    real_tools = M.tools_dir
    fake_tools = tmp_path / "tools"
    fake_tools.mkdir()
    (fake_tools / "bootstrap.json").write_text(json.dumps({"sandbox_python": {"path": str(archive), "sha256": digest}}))
    monkeypatch.setattr(M, "tools_dir", lambda: fake_tools)
    client = FakeClient()
    del client.images[IMAGE].facts["py311"]
    client.handlers[f"{H.BUNDLED_PYTHON} -I -S -c import sys; print('%d.%d' % sys.version_info[:2])"] = {
        "state": "exited", "exit_code": 0, "stdout": b"3.11\n", "stderr": b""}

    def unpack(box, record):
        return {"state": "exited", "exit_code": 0, "stdout": b"", "stderr": b""}

    client.handlers[(f"mkdir -p {H.PYTHON_DIR} && tar -xzf {H.STAGE_DIR}/python311.tar.gz -C {H.PYTHON_DIR} "
                     f"--strip-components=1 --no-same-owner; rc=$?; rm -f {H.STAGE_DIR}/python311.tar.gz; exit $rc")] = unpack
    launcher = Launcher()
    box, _ = make(client, settings(model_url="http://127.0.0.1:30000/v1"), launcher=launcher)

    async def main():
        await box.start()
        await box.destroy()

    run(main())
    monkeypatch.setattr(M, "tools_dir", real_tools)
    assert launcher.channels[0].options["python"] == H.BUNDLED_PYTHON
    assert any(c[0] == "copy_in" and c[1][1] == H.STAGE_DIR for c in client.calls)


def test_blocked_hosts_go_to_etc_hosts_on_a_public_sandbox_only():
    hosts = ["blocked.example", "www.blocked.example"]
    client = FakeClient()
    box, _ = make(client, settings(network="task", blocked_hosts=hosts), network="public", role="verifier")

    async def main():
        await box.start()
        text = client.sandboxes[box.env_id].files["/etc/hosts"].decode()
        await box.destroy()
        return text

    text = run(main())
    assert "0.0.0.0 blocked.example" in text and ":: www.blocked.example" in text
    client = FakeClient()
    box, _ = make(client, settings(blocked_hosts=hosts), network="none", role="verifier")

    async def other():
        await box.start()
        text = client.sandboxes[box.env_id].files["/etc/hosts"].decode()
        await box.destroy()
        return text

    assert "blocked.example" not in run(other())


def test_handles_are_shared_per_image_and_released_after_the_last_user():
    client = FakeClient()
    handles = H.Handles()
    clock = Clock()
    broker = AsyncBroker(client, threads=8, sleep=clock.sleep, clock=clock)
    conf = settings()

    def box(image):
        return H.BrokerSandbox(broker, conf, image=image, network="none", role="verifier", handles=handles,
                               relay_launcher=Launcher(), sleep=clock.sleep, clock=clock)

    async def main():
        a, b, c = box(IMAGE), box(IMAGE), box(IMAGE2)
        await asyncio.gather(a.start(), b.start(), c.start())
        pulls = client.count("image_pull")
        users = handles.users(IMAGE)
        await a.destroy()
        after_one = list(client.released)
        await b.destroy()
        await c.destroy()
        return pulls, users, after_one

    pulls, users, after_one = run(main())
    assert pulls == 2 and users == 2 and after_one == [] and len(client.released) == 2
    assert client.count("env_create") == 3 and client.live() == []


def test_a_destroy_the_broker_refuses_is_recorded_as_a_leftover():
    client = FakeClient()
    client.destroy_errors = [WireError("permission", "env_id", "denied")]
    box, _ = make(client, settings(), role="verifier")

    async def main():
        await box.start()
        await box.destroy()

    run(main())
    assert box.leftover and any(e["kind"] == "leftover" for e in box.events) and box.stopped


def test_lifetime_is_capped_by_the_grant():
    client = FakeClient()
    client.caps["environments"]["limits"]["max_env_lifetime_sec"] = 3600
    box, _ = make(client, settings(lifetime_sec=86400.0), role="verifier")

    async def main():
        await box.start()
        await box.destroy()

    run(main())
    spec = client.calls[[c[0] for c in client.calls].index("env_create")][1][0]
    assert spec["lifetime_sec"] == 3600.0


# == cancellation, the exec user, the start budget, the thread pool ==============


def _handle_of(image: str) -> str:
    return "img-" + hashlib.sha256(image.encode()).hexdigest()[:12]


async def _until(predicate, seconds: float = 5.0) -> None:
    deadline = time.monotonic() + seconds
    while not predicate():
        assert time.monotonic() < deadline, "condition not reached"
        await asyncio.sleep(0.01)


@pytest.mark.parametrize("phase", ["env_create", "env_start", "wait_env"])
def test_start_cancelled_by_harbor_leaves_no_sandbox(phase):
    """Harbor's build timeout (asyncio.wait_for around start) while the broker
    call still runs on the pool: the sandbox it makes is destroyed."""
    client = FakeClient()
    client.slow[phase] = 0.4
    box, _ = make(client, settings(), role="verifier")

    async def main():
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(box.start(), 0.1)
        # wait_for returns once start's own cleanup is done
        return list(client.live()), client.count("env_create"), client.count("env_destroy")

    live, creates, destroys = run(main())
    assert creates == 1 and live == [] and client.live() == [] and destroys == 1
    assert box.stopped and box.env_id is None and client.released == [_handle_of(IMAGE)]
    if phase == "env_create":
        assert any(e["kind"] == "create_reaped" for e in box.events)


def test_start_cancelled_during_the_pull_releases_the_handle_and_creates_nothing():
    client = FakeClient()
    client.slow["job_wait"] = 0.3
    handles = H.Handles()
    box, _ = make(client, settings(), role="verifier", handles=handles)

    async def main():
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(box.start(), 0.1)
        await _until(lambda: client.released)   # the pull goes on and its handle is let go
        return handles.handle(IMAGE), handles.users(IMAGE)

    handle, users = run(main())
    assert client.count("env_create") == 0 and client.live() == []
    assert client.released == [_handle_of(IMAGE)] and handle is None and users == 0


def test_a_cancelled_pull_does_not_strand_a_waiting_trial():
    client = FakeClient()
    client.slow["job_wait"] = 0.2
    handles = H.Handles()
    conf = settings(handle_linger_sec=0)

    async def main():
        a, _ = make(client, conf, role="verifier", handles=handles)
        b, _ = make(client, conf, role="verifier", handles=handles)
        second = asyncio.ensure_future(b.start())
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(a.start(), 0.05)
        await second
        held = (handles.users(IMAGE), list(client.released))
        await b.destroy()
        return held

    (users, released_while_held) = run(main())
    assert client.count("image_pull") == 1 and users == 1 and released_while_held == []
    assert client.released == [_handle_of(IMAGE)] and client.live() == []


def test_cancelled_exec_is_killed_before_the_cancellation_goes_on():
    client = FakeClient()
    box, _ = make(client, settings(), role="verifier")

    async def main():
        await box.start()
        with pytest.raises(asyncio.TimeoutError):   # Harbor's agent timeout
            await asyncio.wait_for(box.exec("hang", timeout_sec=600), 0.2)
        killed_at_return = list(client.kills)
        client.slow["exec_start"] = 0.3              # cancelled while the start is still at the broker
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(box.exec("hang", timeout_sec=600), 0.1)
        killed_after_start = list(client.kills)
        client.slow.pop("exec_start")
        out = await box.exec("echo still usable")
        await box.destroy()
        return killed_at_return, killed_after_start, out

    killed_at_return, killed_after_start, out = run(main())
    assert len(killed_at_return) == 1 and killed_at_return[0][1:] == ("KILL", "group")
    assert len(killed_after_start) == 2 and out.stdout == "still usable\n"
    assert all(r["state"] == "killed" for r in client.execs.values() if "until_done" in r)
    assert box.counters["kills"] == 2 and client.live() == []


def test_non_root_and_numeric_users_get_the_broker_home():
    client = FakeClient()
    client.images[IMAGE].env = ["PATH=/usr/bin:/bin", "FOO=image", "HOME=/root", "USER=root", "LOGNAME=root",
                                "HOSTNAME=sbx", "MAIL=/var/mail/root", "DAYTONA_SANDBOX_ID=abc",
                                "E2B_SANDBOX=true", "E2B_SANDBOX_ID=sbx1"]
    box, _ = make(client, settings(image_env=["FOO=image", "LOGNAME=pinned"]), role="verifier")

    async def main():
        await box.start()
        await box.exec("env", user="agent")
        await box.exec("env", user=1000)
        await box.exec("env", user="agent", env={"HOME": "/var/lib/agent"})
        def refuse(sandbox, record):
            raise WireError("invalid", "user", "no such user")

        client.handlers["refuse"] = refuse
        with pytest.raises(ValueError, match=r"refused the exec request \(user\)"):
            await box.exec("refuse", user="ghost")
        sandbox = client.sandboxes[box.env_id]
        sandbox.destroyed = True
        with pytest.raises(H.ExecLost):
            await box.exec("env")
        sandbox.destroyed = False
        await box.destroy()

    run(main())
    agent, numeric, own = [r for r in client.exec_log if r["argv"][-1] == "env"][:3]
    for record in (agent, numeric):
        assert not {"HOME", "USER", "MAIL", "HOSTNAME", "DAYTONA_SANDBOX_ID", "E2B_SANDBOX"} & set(record["env"])
        assert record["env"]["FOO"] == "image" and record["env"]["LOGNAME"] == "pinned"
    assert agent["user"] == "agent" and numeric["user"] == "1000" and type(numeric["user"]) is str
    assert own["env"]["HOME"] == "/var/lib/agent"   # Harbor's own value still wins
    probe = next(e for e in box.events if e["kind"] == "probe")
    assert probe["dropped"] == ["DAYTONA_SANDBOX_ID", "E2B_SANDBOX", "E2B_SANDBOX_ID", "HOME", "HOSTNAME", "MAIL",
                                "USER"]


def test_start_waits_end_inside_harbors_build_timeout():
    client = FakeClient()
    client.create_errors = [WireError("quota", "provider_capacity", "at capacity")] * 50
    clock = Clock()
    box, broker = make(client, settings(), role="verifier", clock=clock)
    box.start_budget_sec = 600.0   # Harbor 0.23.0's default build timeout
    with pytest.raises(H.CapacityTimeout, match=r"start budget \(600 s, the environment build timeout, less 180 s"):
        run(box.start())
    waits = [e["wait"] for e in box.events if e["kind"] == "capacity_wait"]
    assert sum(waits) <= 600 - 180 and waits[:4] == [5.0, 10.0, 20.0, 40.0]
    assert next(e for e in box.events if e["kind"] == "start_budget")["capacity_wait_reachable"] == 420.0
    assert client.live() == [] and box.stopped
    # the settings' own budget wins, and the pull, start and ready waits are capped by it too
    client = FakeClient()
    box, _ = make(client, settings(start_budget_sec=1500.0), role="verifier")
    box2 = H.BrokerSandbox(box.broker, box.settings, image=IMAGE, network="none", role="verifier",
                           handles=H.Handles(), start_budget_sec=600.0)
    assert box2.start_budget_sec == 1500.0
    run(box.start())
    run(box.destroy())
    assert not any(e["kind"] == "start_budget" for e in box.events)
    [wait_env] = [c for c in client.calls if c[0] == "wait_env"]
    assert wait_env[1][1] == 900


def test_handles_follow_the_event_loop():
    """A process that runs Harbor under two asyncio.run calls: the second loop
    gets fresh handle state, and the handle left lingering on the closed first
    loop (its timer died with it) is released."""
    client = FakeClient()
    handles = H.Handles()
    conf = settings(handle_linger_sec=600)

    def one_trial():
        async def main():
            box, _ = make(client, conf, role="verifier", handles=handles)
            await box.start()
            await box.destroy()
        run(main())

    one_trial()
    assert client.released == [] and client.count("image_pull") == 1   # lingering
    one_trial()
    assert client.released == [_handle_of(IMAGE)] and client.count("image_pull") == 2


def test_the_broker_pool_is_sized_for_concurrent_long_polls():
    """Every trial keeps long polls on the shared pool (its agent's exec and its
    relay); a short call must not queue behind them."""
    assert H.EnvSettings().broker_threads == 384
    with pytest.raises(ValueError, match="broker_threads must be at least 8"):
        H.EnvSettings.load(spec={"broker_threads": 4}, environ={})

    def latency(threads: int, trials: int = 40, polls_per_trial: int = 2) -> float:
        client = FakeClient()
        client.poll_block = 0.6
        clock = Clock()
        broker = AsyncBroker(client, threads=threads, sleep=clock.sleep, clock=clock)
        conf = settings()
        handles = H.Handles()

        async def main():
            boxes = [H.BrokerSandbox(broker, conf, image=IMAGE, network="none", role="verifier", handles=handles,
                                     relay_launcher=Launcher(), sleep=clock.sleep, clock=clock)
                     for _ in range(trials)]
            await asyncio.gather(*(b.start() for b in boxes))
            polls = [asyncio.ensure_future(b.exec("hang")) for b in boxes for _ in range(polls_per_trial)]
            await asyncio.sleep(0.1)    # every long poll is in flight
            started = time.monotonic()
            await asyncio.gather(*(b.exec("echo short") for b in boxes))
            took = time.monotonic() - started
            client.finish_running()
            await asyncio.gather(*polls)
            await asyncio.gather(*(b.destroy() for b in boxes))
            return took

        took = run(main())
        broker.close()
        assert client.live() == []
        return took

    assert latency(threads=384) < 0.5               # 80 long polls, short calls go straight through
    assert latency(threads=64) >= 0.4               # the old pool: short calls wait behind the long polls


# == the Harbor class, on a fake of Harbor 0.23.0 and on the real one ===========


def fake_harbor_modules() -> dict:
    """The Harbor 0.23.0 names the class uses, with their 0.23.0 behaviour."""

    class NetworkMode(str, enum.Enum):
        NO_NETWORK = "no-network"
        PUBLIC = "public"
        ALLOWLIST = "allowlist"

    @dataclasses.dataclass
    class NetworkPolicy:
        network_mode: NetworkMode = NetworkMode.PUBLIC
        allowed_hosts: list = dataclasses.field(default_factory=list)

    @dataclasses.dataclass
    class EnvironmentConfig:
        docker_image: str | None = None
        cpus: int | None = None
        memory_mb: int | None = None
        storage_mb: int | None = None
        gpus: int | None = None
        env: dict = dataclasses.field(default_factory=dict)
        workdir: str | None = None

    @dataclasses.dataclass
    class ExecResult:
        stdout: str | None = None
        stderr: str | None = None
        return_code: int = 0

    @dataclasses.dataclass
    class EnvironmentCapabilities:
        gpus: bool = False
        tpus: bool = False
        disable_internet: bool = False
        network_allowlist: bool = False
        network_allowlist_hostnames: bool = False
        network_allowlist_wildcard_hostnames: bool = False
        network_allowlist_ipv4_addresses: bool = False
        network_allowlist_ipv6_addresses: bool = False
        network_allowlist_ipv4_cidrs: bool = False
        network_allowlist_ipv6_cidrs: bool = False
        dynamic_network_policy: bool = False
        windows: bool = False
        mounted: bool = False
        docker_compose: bool = False

    @dataclasses.dataclass
    class EnvironmentResourceCapabilities:
        cpu_limit: bool = False
        cpu_request: bool = False
        memory_limit: bool = False
        memory_request: bool = False

    class BaseEnvironment(abc.ABC):
        def __init__(self, environment_dir, environment_name, session_id, trial_paths, task_env_config,
                     logger=None, override_cpus=None, override_memory_mb=None, override_storage_mb=None,
                     override_gpus=None, persistent_env=None, mounts=None, network_policy=None,
                     phase_network_policies=None, *args, **kwargs):
            self.environment_dir = environment_dir
            self.environment_name = environment_name
            self.session_id = session_id
            self.trial_paths = trial_paths
            self.default_user = None
            self.task_env_config = task_env_config
            self._persistent_env = dict(persistent_env or {})
            self._mounts = list(mounts or [])
            self._network_policy = network_policy or NetworkPolicy()
            self._phase_network_policies = list(phase_network_policies or [])
            for name, value in (("cpus", override_cpus), ("memory_mb", override_memory_mb),
                                ("storage_mb", override_storage_mb), ("gpus", override_gpus)):
                if value is not None:
                    setattr(task_env_config, name, value)
            if task_env_config.env:
                self._persistent_env = {**task_env_config.env, **self._persistent_env}
            self._validate_definition()
            if (task_env_config.gpus or 0) > 0 and not self.capabilities.gpus:
                raise RuntimeError("Task requires GPU(s)")
            self._validate_network_policy_support()

        @property
        def capabilities(self):
            return EnvironmentCapabilities()

        def validate_network_policy_support(self, policy=None):
            policy = policy or self._network_policy
            if policy.network_mode == NetworkMode.NO_NETWORK and not self.capabilities.disable_internet:
                raise ValueError("no-network is not supported")
            if policy.network_mode == NetworkMode.ALLOWLIST and not self.capabilities.network_allowlist:
                raise ValueError("allowlist is not supported")

        def _validate_network_policy_support(self):
            self.validate_network_policy_support()
            for policy in self._phase_network_policies:
                self.validate_network_policy_support(policy)

        async def set_network_policy(self, policy):
            self.validate_network_policy_support(policy)
            if policy == self._network_policy:
                return
            if not self.capabilities.dynamic_network_policy:
                raise ValueError("cannot change network policy after start")
            await self._apply_network_policy(policy)
            self._network_policy = policy

        async def _apply_network_policy(self, policy):
            raise NotImplementedError

        def _merge_env(self, env):
            if not self._persistent_env and not env:
                return None
            merged = dict(self._persistent_env)
            merged.update(env or {})
            return merged or None

        def _resolve_user(self, user):
            return user if user is not None else self.default_user

        def _mount_targets(self, *, writable_only=False):
            return [m["target"] for m in self._mounts if not (writable_only and m.get("read_only"))]

        async def ensure_dirs(self, dirs, *, chmod=None):
            if dirs:
                return await self.exec("mkdir -p " + " ".join(dirs), user="root")
            return None

        async def _upload_environment_dir_after_start(self):
            return None

        @staticmethod
        @abc.abstractmethod
        def type():
            ...

        @abc.abstractmethod
        def _validate_definition(self):
            ...

        @abc.abstractmethod
        async def start(self, force_build):
            ...

        @abc.abstractmethod
        async def stop(self, delete):
            ...

        @abc.abstractmethod
        async def upload_file(self, source_path, target_path):
            ...

        @abc.abstractmethod
        async def upload_dir(self, source_dir, target_dir):
            ...

        @abc.abstractmethod
        async def download_file(self, source_path, target_path):
            ...

        @abc.abstractmethod
        async def download_dir(self, source_dir, target_dir):
            ...

        @abc.abstractmethod
        async def exec(self, command, cwd=None, env=None, timeout_sec=None, user=None):
            ...

    def module(name, **attrs):
        mod = types.ModuleType(name)
        mod.__dict__.update(attrs)
        return mod

    return {
        "harbor": module("harbor", __version__="0.23.0", __path__=[]),
        "harbor.environments": module("harbor.environments", __path__=[]),
        "harbor.environments.base": module("harbor.environments.base", BaseEnvironment=BaseEnvironment,
                                           ExecResult=ExecResult),
        "harbor.environments.capabilities": module("harbor.environments.capabilities",
                                                   EnvironmentCapabilities=EnvironmentCapabilities,
                                                   EnvironmentResourceCapabilities=EnvironmentResourceCapabilities),
        "harbor.models": module("harbor.models", __path__=[]),
        "harbor.models.task": module("harbor.models.task", __path__=[]),
        "harbor.models.task.config": module("harbor.models.task.config", NetworkMode=NetworkMode,
                                            NetworkPolicy=NetworkPolicy, EnvironmentConfig=EnvironmentConfig),
    }


def _real_harbor_023() -> bool:
    try:
        from importlib.metadata import version

        return version("harbor").startswith(H.HARBOR_SERIES)
    except Exception:  # noqa: BLE001
        return False


@pytest.fixture(params=["fake", "real"])
def harbor_api(request, monkeypatch, tmp_path):
    """``(cls, make_env, NetworkMode, NetworkPolicy)`` on the fake or on the real Harbor 0.23.0."""
    if request.param == "real":
        if not _real_harbor_023():
            pytest.skip("Harbor 0.23.0 is not installed here (the image's aes venv has it)")
        from harbor.models.task.config import EnvironmentConfig, NetworkMode, NetworkPolicy
        from harbor.models.trial.paths import TrialPaths

        paths = TrialPaths(trial_dir=tmp_path / "trial")
    else:
        for name, mod in fake_harbor_modules().items():
            monkeypatch.setitem(sys.modules, name, mod)
        config = sys.modules["harbor.models.task.config"]
        EnvironmentConfig, NetworkMode, NetworkPolicy = config.EnvironmentConfig, config.NetworkMode, config.NetworkPolicy
        paths = tmp_path / "trial"
    monkeypatch.setattr(H, "_CLASS", None)
    cls = H.D153BrokerEnvironment
    (tmp_path / "envdir").mkdir(exist_ok=True)

    def make_env(session="task__abc__env", image=IMAGE, network_policy=None, phases=None, **options):
        cfg = {k: options.pop(k) for k in ("cpus", "memory_mb", "storage_mb", "workdir") if k in options}
        return cls(environment_dir=tmp_path / "envdir", environment_name="task", session_id=session,
                   trial_paths=paths, task_env_config=EnvironmentConfig(docker_image=image, **cfg),
                   network_policy=network_policy, phase_network_policies=phases, **options)

    yield cls, make_env, NetworkMode, NetworkPolicy
    monkeypatch.setattr(H, "_CLASS", None)


def test_harbor_class_runs_a_trial_and_stop_destroys_whatever_the_flag(harbor_api):
    cls, make_env, NetworkMode, NetworkPolicy = harbor_api
    assert cls.type() == "d153" and not cls.__abstractmethods__
    client = FakeClient()
    H.set_broker(AsyncBroker(client, threads=8))

    async def main():
        env = make_env(persistent_env={"TASK_VAR": "t"}, d153={"handle_linger_sec": 0, "pi_layer": None},
                       sandbox_timeout_sec=7200)
        await env.start(force_build=False)
        hello = await env.exec("echo hello")
        listed = await env.exec("env", env={"X": "1"})
        await env.stop(delete=False)
        stops_after_first = client.count("env_destroy")
        await env.stop(delete=True)
        again = make_env(d153={"handle_linger_sec": 0, "pi_layer": None})
        await again.start(force_build=False)
        await again.stop(delete=True)
        return env, hello, listed, stops_after_first

    env, hello, listed, stops_after_first = run(main())
    assert hello.stdout == "hello\n" and hello.return_code == 0
    values = dict(line.split("=", 1) for line in listed.stdout.splitlines())
    assert values["TASK_VAR"] == "t" and values["X"] == "1" and values["OMP_NUM_THREADS"] == "4"
    assert stops_after_first == 1 and client.count("env_destroy") == 2 and client.live() == []
    assert env._d153.stops == [False, True]
    spec = client.calls[[c[0] for c in client.calls].index("env_create")][1][0]
    assert spec["network"] == "none" and spec["lifetime_sec"] == 7200.0
    note = [e for e in env._d153_sandbox.events if e["kind"] == "note"]
    assert note and "network none" in note[0]["note"]   # Harbor's default policy is public; Work runs none


def test_harbor_class_refuses_before_any_sandbox(harbor_api):
    cls, make_env, NetworkMode, NetworkPolicy = harbor_api
    client = FakeClient()
    H.set_broker(AsyncBroker(client, threads=8))
    with pytest.raises(ValueError, match="pinned by sha256"):
        make_env(image="ubuntu:22.04")
    with pytest.raises(H.ShapeRefused, match="cpus 8 > 4"):
        make_env(cpus=8)
    with pytest.raises(H.ShapeRefused, match="storage_mb 20480"):
        make_env(storage_mb=20480)
    make_env(cpus=8, d153={"oversize": "clamp"})
    allow = NetworkPolicy(network_mode=NetworkMode.ALLOWLIST, allowed_hosts=["example.org"])
    with pytest.raises(ValueError, match="allowlist"):
        make_env(network_policy=allow, d153={"network": "task"})
    make_env(network_policy=allow)   # Work's mode: enforced as network none
    with pytest.raises(H.NetworkRefused, match="one network"):
        make_env(network_policy=NetworkPolicy(network_mode=NetworkMode.NO_NETWORK),
                 phases=[NetworkPolicy(network_mode=NetworkMode.PUBLIC)], d153={"network": "task"})
    assert client.calls == []


def test_harbor_class_task_network_and_policy_changes(harbor_api):
    cls, make_env, NetworkMode, NetworkPolicy = harbor_api
    client = FakeClient()
    H.set_broker(AsyncBroker(client, threads=8))

    async def main():
        judge = make_env(network_policy=NetworkPolicy(network_mode=NetworkMode.PUBLIC),
                         d153={"network": "task", "handle_linger_sec": 0, "pi_layer": None,
                               "blocked_hosts": ["blocked.example"]})
        await judge.start(force_build=False)
        hosts = client.sandboxes[judge._d153_sandbox.env_id].files["/etc/hosts"].decode()
        await judge.stop(delete=True)
        work = make_env(network_policy=NetworkPolicy(network_mode=NetworkMode.NO_NETWORK),
                        d153={"handle_linger_sec": 0, "pi_layer": None})
        await work.start(force_build=False)
        await work.set_network_policy(NetworkPolicy(network_mode=NetworkMode.PUBLIC))
        await work.stop(delete=False)
        return hosts, work

    hosts, work = run(main())
    creates = [c[1][0] for c in client.calls if c[0] == "env_create"]
    assert [s["network"] for s in creates] == ["public", "none"]
    assert "0.0.0.0 blocked.example" in hosts
    assert any("kept as network none" in n for n in work._d153_notes)


def test_harbor_class_agent_gets_the_relay_url(harbor_api, tmp_path, monkeypatch):
    cls, make_env, NetworkMode, NetworkPolicy = harbor_api
    client = FakeClient()
    H.set_broker(AsyncBroker(client, threads=8))
    launcher = Launcher()
    monkeypatch.setattr(M, "launch", launcher)
    layer = pi_layer(tmp_path)

    async def main():
        env = make_env(d153={"handle_linger_sec": 0, "pi_layer": str(layer), "model_url": "http://127.0.0.1:30000/v1"})
        await env.start(force_build=False)
        url = env.model_base_url
        await env.stop(delete=False)
        verifier = make_env(session="task__abc__verifier__grade",
                            d153={"handle_linger_sec": 0, "pi_layer": str(layer),
                                  "model_url": "http://127.0.0.1:30000/v1"})
        await verifier.start(force_build=False)
        await verifier.stop(delete=False)
        return url

    url = run(main())
    assert url == "http://127.0.0.1:24680/s/d153/v1" and len(launcher.channels) == 1 and launcher.channels[0].closed


@pytest.mark.parametrize("mode", ["separate", "shared"])
def test_real_harbor_single_step_trial_runs_through_the_broker(mode, tmp_path, monkeypatch):
    """Harbor 0.23.0's own SingleStepTrial with the oracle agent on the fake
    broker: in separate mode the agent's sandbox is destroyed before the
    verifier's is created; in shared mode the verifier runs in the agent's."""
    if not _real_harbor_023():
        pytest.skip("Harbor 0.23.0 is not installed here (the image's aes venv has it)")
    from harbor.models.trial.config import AgentConfig as TrialAgent
    from harbor.models.trial.config import EnvironmentConfig as TrialEnvironment
    from harbor.models.trial.config import TaskConfig as TrialTask
    from harbor.models.trial.config import TrialConfig
    from harbor.trial.trial import Trial

    monkeypatch.setattr(H, "_CLASS", None)
    task = tmp_path / "task"
    for sub in ("environment", "solution", "tests"):
        (task / sub).mkdir(parents=True)
    (task / "instruction.md").write_text("Write the marker.\n")
    (task / "solution" / "solve.sh").write_text("#!/bin/bash\necho solved > /app/marker\n")
    (task / "tests" / "test.sh").write_text("#!/bin/bash\necho 1 > /logs/verifier/reward.txt\n")
    (task / "task.toml").write_text(
        '[task]\nname = "d153/trial-shape"\n\n[agent]\ntimeout_sec = 60\n\n'
        f'[verifier]\ntimeout_sec = 60\nenvironment_mode = "{mode}"\n\n'
        f'[environment]\ndocker_image = "{IMAGE}"\nnetwork_mode = "no-network"\n')
    client = FakeClient()
    ran: dict = {}

    def solve(box, record):
        for path in ("/logs/agent", "/logs/artifacts"):
            box.mkdirs(path)
        box.files["/app/marker"] = b"solved\n"
        box.files["/logs/agent/oracle.txt"] = b""
        ran["agent"] = box.env_id
        return {"state": "exited", "exit_code": 0, "stdout": b"", "stderr": b""}

    def grade(box, record):
        ran["verifier"] = box.env_id
        ran["marker_seen"] = "/app/marker" in box.files
        box.mkdirs("/logs/verifier")
        box.files["/logs/verifier/reward.txt"] = b"1\n"
        box.files["/logs/verifier/test-stdout.txt"] = b""
        return {"state": "exited", "exit_code": 0, "stdout": b"", "stderr": b""}

    respond = client.respond

    def routed(box, record):
        command = record["argv"][-1] if record["argv"][:1] != ["/bin/sh"] or len(record["argv"]) == 3 else ""
        if "/solution/solve.sh" in command and "chmod" not in command:
            return solve(box, record)
        if "/tests/test.sh" in command and "chmod" not in command:
            return grade(box, record)
        return respond(box, record)

    client.respond = routed
    H.set_broker(AsyncBroker(client, threads=16))
    config = TrialConfig(
        task=TrialTask(path=task), trials_dir=tmp_path / "trials", trial_name="shape__abc",
        agent=TrialAgent(name="oracle"),
        environment=TrialEnvironment(import_path=f"{H.__name__}:D153BrokerEnvironment",
                                     kwargs={"d153": {"handle_linger_sec": 0, "pi_layer": None}}))

    async def main():
        trial = await Trial.create(config)
        return await trial.run()

    result = run(main())
    assert result.exception_info is None, result.exception_info
    assert result.verifier_result.rewards == {"reward": 1.0}
    order = [(c[0], c[1][0] if c[0] == "env_destroy" else None) for c in client.calls
             if c[0] in ("env_create", "env_destroy")]
    assert client.live() == [] and len(client.released) == client.count("image_pull")
    if mode == "separate":
        agent_env, verifier_env = ran["agent"], ran["verifier"]
        assert agent_env != verifier_env and not ran["marker_seen"]
        assert [k for k, _ in order] == ["env_create", "env_destroy", "env_create", "env_destroy"]
        assert order[1][1] == agent_env and order[3][1] == verifier_env   # agent gone before the verifier exists
        specs = [c[1][0] for c in client.calls if c[0] == "env_create"]
        assert [s["network"] for s in specs] == ["none", "none"]
    else:
        assert ran["agent"] == ran["verifier"] and ran["marker_seen"]
        assert [k for k, _ in order] == ["env_create", "env_destroy"]


# == the Pi relay, end to end with relayd ======================================


def test_model_route_parsing_and_targets():
    route = M.ModelRoute.parse("http://127.0.0.1:30000/v1/")
    assert (route.host, route.port, route.path, route.proxy_url) == ("127.0.0.1", 30000, "/v1", "http://127.0.0.1:30000")
    assert route.sandbox_base_url() == "http://127.0.0.1:24680/s/d153/v1"
    assert route.forward_target("/s/d153/v1/chat/completions", "d153") == "/v1/chat/completions"
    assert route.forward_target("/s/d153/v1/chat/completions?x=1", "d153") == "/v1/chat/completions?x=1"
    assert route.forward_target("/s/d153/v1/responses", "d153") == "/v1/responses"
    assert route.forward_target("/s/d153/v1/completions", "d153") == "/v1/completions"
    for target in ("/s/d153/admin", "/s/beef/v1/chat/completions", "/s/d153/v1/../admin", "/s/d153",
                   # a server's own POST endpoints (SGLang and its router) stay out of reach
                   "/s/d153/v1/update_weights_from_disk", "/s/d153/update_weights_from_tensor", "/s/d153/v1",
                   "/s/d153/v1/flush_cache", "/s/d153/v1/chat/completions/x", "/s/d153/v1/models",
                   # percent encoded dot segments, slashes and backslashes, any case
                   "/s/d153/v1/%2e%2e/flush_cache", "/s/d153/v1/%2E%2E/x", "/s/d153/v1%2fchat/completions",
                   "/s/d153/v1/chat%2Fcompletions", "/s/d153/v1/chat/completions%5c", "/s/d153/v1\\chat/completions"):
        assert route.forward_target(target, "d153") is None, target
    with pytest.raises(M.RelayConfigError, match="needs the path of its API"):
        M.ModelRoute.parse("http://localhost:8000")
    custom = M.ModelRoute.parse("http://127.0.0.1:30000/v1", endpoints=("/messages",))
    assert custom.forward_target("/s/d153/v1/messages", "d153") == "/v1/messages"
    assert custom.forward_target("/s/d153/v1/chat/completions", "d153") is None
    for endpoints in ((), ("messages",), ("/../admin",), ("/a b",)):
        with pytest.raises(M.RelayConfigError, match="relay endpoints"):
            M.ModelRoute.parse("http://127.0.0.1:30000/v1", endpoints=endpoints)
    with pytest.raises(ValueError, match="relay endpoints"):
        H.EnvSettings.load(spec={"model_url": "http://127.0.0.1:30000/v1", "relay_endpoints": ["x"]}, environ={})
    session = M.ModelRoute.parse("http://127.0.0.1:4000", "session")
    assert session.forward_target("/s/d153/v1/x", "d153") == "/s/d153/v1/x"
    for url in ("https://h:1/v1", "http://h:1/v1?q=1", "ftp://h/", "http://u:p@h:1/", ""):
        with pytest.raises(M.RelayConfigError):
            M.ModelRoute.parse(url)
    with pytest.raises(M.RelayConfigError, match="no path"):
        M.ModelRoute.parse("http://h:1/v1", "session")


def test_pi_relay_carries_model_calls_to_the_server_path(tmp_path):
    from test_relay import PY311, LocalBroker, ScriptServer, free_port, json_answer, raw_post
    from d153nel.relay import replay as P

    seen = []

    def handler(index, req):
        seen.append((req.method, req.target, [h for h in req.headers if h.lower().startswith("host:")]))
        body = json.dumps({"choices": [{"message": {"content": f"answer {index}"}}]}).encode()
        return json_answer(body)

    async def main():
        server = ScriptServer(handler)
        local = LocalBroker()
        broker = AsyncBroker(local, threads=16)
        port = free_port()
        route = M.ModelRoute.parse(f"http://127.0.0.1:{server.port}/v1")
        channel = await M.launch(broker, "local-env", route, port=port, sid="d153", python=PY311,
                                 relayd=str(tmp_path / "sb/opt/d153/relayd.py"),
                                 run_dir=str(tmp_path / "sb/opt/d153/run"), heartbeat=0.5, poll_sec=2.0)
        task = asyncio.get_running_loop().create_task(channel.run())
        await channel.wait_ready(30)
        results = await asyncio.to_thread(P.replay, "127.0.0.1", port, [
            raw_post("/s/d153/v1/chat/completions", b'{"model":"m","messages":[]}', sid_host=f"127.0.0.1:{port}"),
            raw_post("/s/d153/admin", b"{}", sid_host=f"127.0.0.1:{port}"),
            raw_post("/s/beef/v1/chat/completions", b"{}", sid_host=f"127.0.0.1:{port}"),
        ])
        await channel.idle()
        stats = await channel.close()
        await asyncio.wait_for(task, 30)
        local.close()
        broker.close()
        server.stop()
        return results, stats, server.port

    results, stats, server_port = run(main())
    assert [r["status"] for r in results] == [200, 404, 404]
    body = base64.b64decode(results[0]["raw_b64"]).split(b"\r\n\r\n", 1)[1]
    assert json.loads(body)["choices"][0]["message"]["content"] == "answer 0"
    assert seen == [("POST", "/v1/chat/completions", [f"Host: 127.0.0.1:{server_port}"])]
    assert stats["calls"] == 2 and stats["refused"] >= 1


def test_wording_of_the_new_files():
    for path in (TOOLS / "rl" / "d153rl" / "harbor_env.py", TOOLS / "rl" / "d153rl" / "modelrelay.py",
                 Path(__file__)):
        text = path.read_text()
        assert chr(0x2014) not in text and chr(0x2013) not in text, path
