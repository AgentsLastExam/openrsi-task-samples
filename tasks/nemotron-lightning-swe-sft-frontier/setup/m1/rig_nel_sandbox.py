"""NeMo Evaluator ``Sandbox`` and ``SandboxManager`` over the public RSI
sandbox client: the M1 rig's recording driver.

PLUG POINT (WP2). This is not the d153 backend. It exists so the rig can
run NeMo Evaluator's own code (HarborSolver, the lifecycles, the verify,
OpenHands and Terminus 2 with the reference patches) against E2B envs
before WP2 lands, to record request sequences and exercise the broker.
``nel_run.py`` takes the manager class from ``D153_M1_BACKEND``
(``module:Class``, default this module's ``RigSandboxManager``); once
``environment/tools/d153nel/backend.py`` exists, point it at
``d153nel.backend:RsiSandboxManager``.

What it reproduces from the reference ECS sandbox (``NEL 230c8411
sandbox/ecs_fargate.py``): the exec command string (``export K=V ... &&``,
``cd <cwd> &&``, ``su -s /bin/bash <user> -c``), ``bash -c`` execution with
the environment of the container's login shell (captured once per sandbox
with ``sh -lc env``), separate stdout and stderr, and the timeout result
``rc 124, stdout "", stderr "timed out after {t}s"``. Commands whose argv
plus environment exceed the broker's 64 KiB cap are staged as a script file
(counted). Uploads and downloads use ``stage_put`` plus ``copy_in`` and
``copy_out``. Image pulls are reference counted per manager and released
when the last sandbox of an image stops (B1); ``quota`` on a pull (B2) and
``busy`` (B3) are retried with backoff before the sandbox starts.

Rig stand ins, labelled as such in every record: the L_task layer of a
SWE-bench Verified task image (the real uv 0.7.13 installer replayed from
``file://`` plus ``mkdir -p /logs``, as WP4 will) and, for an offline
verify sandbox, a loopback package index (``python3.11 -m http.server``
over the rig mirror built by ``bootstrap.py``, as WP5's pymirrord will) and,
when given, the replay of the verifier's GitHub raw fetches
(``rig_ghraw.py``).
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import random
import shlex
import sys
import tarfile
import threading
import time
import uuid
from pathlib import Path, PurePosixPath
from typing import Any, Callable

from nemo_evaluator.sandbox.base import ExecResult, OutsideEndpoint, SandboxSpec
from nemo_evaluator.sandbox.manager import SandboxManager

logger = logging.getLogger("d153.m1.rig_sandbox")

MIB = 1024 * 1024
COMMAND_CAP = 64 * 1024
RIG_DIR = "/opt/d153rig"
MIRROR_PORT = 8765
GHRAW_PORT = 8766


def _client_module():
    path = os.environ.get("RSI_SANDBOX_PYTHONPATH")
    if not path:
        raise RuntimeError("RSI_SANDBOX_PYTHONPATH is not set (source the broker's endpoint.env)")
    if path not in sys.path:
        sys.path.insert(0, path)
    import rsi_sandbox_client  # noqa: E402

    return rsi_sandbox_client


def ecs_shell_command(command: str, cwd: str | None, env: dict[str, str] | None, user) -> str:
    """``EcsFargateSandbox.exec`` (NEL 230c8411 sandbox/ecs_fargate.py:1384-1410)."""
    shell_cmd = command
    if env:
        exports = " ".join(f"{k}={v}" for k, v in env.items())
        shell_cmd = f"export {exports} && {shell_cmd}"
    if cwd:
        shell_cmd = f"cd {cwd} && {shell_cmd}"
    if user is not None:
        if isinstance(user, int):
            shell_cmd = f'su -s /bin/bash "$(getent passwd {user} | cut -d: -f1)" -c {shlex.quote(shell_cmd)}'
        else:
            shell_cmd = f"su -s /bin/bash {shlex.quote(str(user))} -c {shlex.quote(shell_cmd)}"
    return shell_cmd


def _argv_bytes(argv, env=None) -> int:
    return sum(len(a.encode()) for a in argv) + sum(len(k.encode()) + len(v.encode()) for k, v in (env or {}).items())


def _tar_one(name: str, data: bytes, mode: int = 0o644) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w", format=tarfile.PAX_FORMAT) as archive:
        info = tarfile.TarInfo(name)
        info.size = len(data)
        info.mode = mode
        info.mtime = int(time.time())
        archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def _tar_tree(root: Path, arcname: str) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w", format=tarfile.PAX_FORMAT) as archive:
        archive.add(str(root), arcname=arcname, filter=lambda info: None if info.islnk() else info)
    return buffer.getvalue()


class RigConfig:
    """Per run settings of the rig manager (plain attributes)."""

    def __init__(self, *, images: list[dict], agent_network: str = "none",
                 verify_network: str = "none", l_task_dir: str | None = None,
                 mirror_dir: str | None = None, ghraw_dir: str | None = None, records_dir: str,
                 lifetime_sec: int = 3300,
                 endpoint_rewrite: Callable[[str], str] | None = None,
                 on_agent_ready=None, before_stop=None):
        self.images = images
        self.agent_network = agent_network
        self.verify_network = verify_network
        self.l_task_dir = l_task_dir
        self.mirror_dir = mirror_dir
        self.ghraw_dir = ghraw_dir
        self.records_dir = Path(records_dir)
        self.records_dir.mkdir(parents=True, exist_ok=True)
        self.lifetime_sec = lifetime_sec
        self.endpoint_rewrite = endpoint_rewrite or (lambda url: url)
        self.on_agent_ready = on_agent_ready
        self.before_stop = before_stop


class RigSandbox:
    """One NEL sandbox = one RSI env with one service ``main``."""

    def __init__(self, spec: SandboxSpec, manager: "RigSandboxManager") -> None:
        self._spec = spec
        self._mgr = manager
        self.env_id: str | None = None
        self.ref: str | None = None
        self.kind: str | None = None
        self.phase = "agent" if "HARBOR_TASK_DIR" in (spec.env or {}) else "verify"
        self.network = None
        self._base_env: dict[str, str] = {}
        self._extra_env: dict[str, str] = {}
        self._started = False
        self._stopped = False
        self._endpoints: dict[str, str] = {}
        self._staged = 0
        self.background: dict[str, str] = {}
        self.notes: dict[str, Any] = {}

    # Properties of the protocol.
    @property
    def spec(self) -> SandboxSpec:
        return self._spec

    @property
    def is_running(self) -> bool:
        return self._started and not self._stopped

    @property
    def container_ip(self) -> str | None:
        return None

    def resolve_outside_endpoint(self, url: str) -> str:
        return self._mgr.cfg.endpoint_rewrite(url)

    def resolved_endpoint_url(self, env_var: str) -> str | None:
        url = self._endpoints.get(env_var)
        return None if url is None else self._mgr.cfg.endpoint_rewrite(url)

    async def __aenter__(self):
        await self.start()
        return self

    async def __aexit__(self, *exc):
        await self.stop()

    # Lifecycle.
    async def start(self, *, outside_endpoints: list[OutsideEndpoint] | None = None) -> None:
        for endpoint in outside_endpoints or ():
            self._endpoints[endpoint.env_var] = endpoint.url
        image = self._mgr.image_for(self._spec)
        self.ref, self.kind = image["ref"], image["kind"]
        self.network = self._mgr.cfg.agent_network if self.phase == "agent" else self._mgr.cfg.verify_network
        handle = await self._mgr.acquire_handle(self.ref)
        try:
            spec = {
                "version": 1,
                "network": self.network,
                "lifetime_sec": self._mgr.cfg.lifetime_sec,
                "disk_mb": 20480,
                "services": {"main": {
                    "image": handle,
                    "command": ["sleep", "infinity"],
                    "cpus": self._mgr.shape["cpus"],
                    "memory_mb": self._mgr.shape["memory_mb"],
                }},
            }
            created = await self._mgr.call("env_create", spec)
            self.env_id = created["env_id"]
            self._mgr.live[self.env_id] = self
            await self._mgr.call("env_start", self.env_id, 600)
            status = await self._mgr.call("wait_env", self.env_id, 900)
            if status.get("state") != "ready":
                raise RuntimeError(f"env {self.env_id} not ready: {status}")
            self._started = True
            if self.kind == "swe" and self._mgr.cfg.l_task_dir:
                await self._apply_l_task()
            await self._capture_login_env()
            if self.kind == "swe" and self.phase == "verify" and self.network == "none" and self._mgr.cfg.mirror_dir:
                await self._start_mirror()
            self._mgr.event("start", self, ref=self.ref, network=self.network)
            if self.phase == "agent" and self._mgr.cfg.on_agent_ready is not None:
                await self._mgr.cfg.on_agent_ready(self)
        except BaseException:
            await self.stop()
            raise

    async def _apply_l_task(self) -> None:
        """Rig stand in for WP4's L_task (standard variant): the task
        Dockerfile's ``RUN curl -LsSf https://astral.sh/uv/0.7.13/install.sh
        | sh`` replayed with the real installer and archive from ``file://``,
        then ``RUN mkdir -p /logs``; as root, no login profile, image ENV."""
        started = time.monotonic()
        await self.put_tree(Path(self._mgr.cfg.l_task_dir), f"{RIG_DIR}/l_task")
        result = await self.raw_exec(
            ["/bin/sh", "-c",
             f"INSTALLER_DOWNLOAD_URL=file://{RIG_DIR}/l_task sh {RIG_DIR}/l_task/uv-installer-0.7.13.sh "
             f"&& mkdir -p /logs && rm -rf {RIG_DIR}/l_task"],
            timeout=300,
        )
        self.notes["l_task"] = {"rc": result.return_code, "seconds": round(time.monotonic() - started, 1),
                                "stdout_tail": result.stdout[-400:], "stderr_tail": result.stderr[-400:]}
        if result.return_code != 0:
            raise RuntimeError(f"L_task stand in failed: {result.stderr[-500:]}")

    async def _capture_login_env(self) -> None:
        """The reference exec server inherits the container's ``sh -lc``
        start environment (design 5.4); capture it once, minus E2B's own."""
        result = await self.raw_exec(["/bin/sh", "-lc", "env -0"], env=dict(self._spec.env or {}), timeout=60)
        env = {}
        for item in result.stdout.split("\0"):
            key, sep, value = item.partition("=")
            if sep and key and not key.startswith("E2B_"):
                env[key] = value
        self._base_env = env
        self.notes["login_env_keys"] = sorted(env)
        self.notes["login_path"] = env.get("PATH")

    async def _start_mirror(self) -> None:
        started = time.monotonic()
        await self.put_tree(Path(self._mgr.cfg.mirror_dir), f"{RIG_DIR}/mirror", exclude_lock=False)
        python = "/opt/miniconda3/bin/python3.11"
        exec_id = await self._mgr.call(
            "exec_start", self.env_id, "main",
            [python, "-I", "-m", "http.server", str(MIRROR_PORT), "--bind", "127.0.0.1",
             "--directory", f"{RIG_DIR}/mirror"],
        )
        self.background["mirror"] = exec_id
        ok = await self.raw_exec(
            ["/bin/sh", "-c", f"for i in $(seq 50); do {python} -I -c \"import urllib.request as u; u.urlopen('http://127.0.0.1:{MIRROR_PORT}/simple/', timeout=2)\" 2>/dev/null && exit 0; sleep 0.2; done; exit 1"],
            timeout=60,
        )
        index = f"http://127.0.0.1:{MIRROR_PORT}/simple"
        self._extra_env = {"PIP_INDEX_URL": index, "UV_DEFAULT_INDEX": index}
        if self._mgr.cfg.ghraw_dir:
            await self._start_ghraw(python)
        self.notes["mirror"] = {"ready": ok.return_code == 0, "seconds": round(time.monotonic() - started, 1),
                                "env": self._extra_env}

    async def _start_ghraw(self, python: str) -> None:
        """Replay of the verifier's raw.githubusercontent.com fetches
        (``rig_ghraw.py``): a loopback CONNECT proxy with a throwaway CA."""
        root = f"{RIG_DIR}/ghraw"
        await self.put_tree(Path(self._mgr.cfg.ghraw_dir), root)
        await self.put_bytes(f"{RIG_DIR}/rig_ghraw.py", (Path(__file__).parent / "rig_ghraw.py").read_bytes())
        self.background["ghraw"] = await self._mgr.call(
            "exec_start", self.env_id, "main",
            [python, "-I", f"{RIG_DIR}/rig_ghraw.py", "serve", "--root", root, "--port", str(GHRAW_PORT)],
        )
        proxy = f"http://127.0.0.1:{GHRAW_PORT}"
        self._extra_env.update({
            "HTTPS_PROXY": proxy, "https_proxy": proxy, "HTTP_PROXY": proxy, "http_proxy": proxy,
            "NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost",
            "REQUESTS_CA_BUNDLE": f"{root}/tls/ca.pem",
        })

    async def stop(self) -> None:
        if self._stopped:
            return
        self._stopped = True
        try:
            if self._started and self._mgr.cfg.before_stop is not None:
                try:
                    await self._mgr.cfg.before_stop(self)
                except Exception:  # noqa: BLE001
                    logger.exception("before_stop hook failed")
            for name in ("mirror", "ghraw"):
                if name not in self.background:
                    continue
                try:
                    log = await self._mgr.read_stream(self.background[name], "stderr")
                    self.notes[f"{name}_access_log"] = log.decode("utf-8", "replace")[-500000:]
                except Exception as error:  # noqa: BLE001
                    self.notes[f"{name}_access_log_error"] = str(error)
        finally:
            if self.env_id is not None:
                try:
                    await self._mgr.call("env_destroy", self.env_id)
                except Exception:  # noqa: BLE001
                    logger.exception("env_destroy %s failed", self.env_id)
                self._mgr.live.pop(self.env_id, None)
                self._mgr.event("stop", self, notes=self.notes, staged_commands=self._staged)
            if self.ref is not None:
                await self._mgr.release_handle(self.ref)

    # Exec.
    async def raw_exec(self, argv: list[str], *, env: dict[str, str] | None = None,
                       timeout: float | None = None, user: str = "root") -> ExecResult:
        """An exec through the broker, outside NEL's command form."""
        view = await self._mgr.run_exec(self.env_id, argv, env=env or {}, timeout=timeout, user=user)
        return ExecResult(view["stdout"].decode("utf-8", "replace"), view["stderr"].decode("utf-8", "replace"),
                          view.get("exit_code") if view.get("exit_code") is not None else -1)

    async def exec(self, command: str, timeout_sec: float = 180, *, cwd: str | None = None,
                   env: dict[str, str] | None = None, user: str | int | None = None) -> ExecResult:
        shell_cmd = ecs_shell_command(command, cwd, env, user)
        base = {**self._base_env, **self._extra_env}
        prefix = ["/usr/bin/env", "-i", *[f"{k}={v}" for k, v in base.items()], "/bin/bash"]
        argv = prefix + ["-c", shell_cmd]
        staged = False
        if _argv_bytes(argv) > COMMAND_CAP:
            self._staged += 1
            name = f"cmd-{self._staged}-{uuid.uuid4().hex[:8]}.sh"
            await self.put_bytes(f"{RIG_DIR}/run/{name}", shell_cmd.encode(), 0o700)
            argv = prefix + [f"{RIG_DIR}/run/{name}"]
            staged = True
        started = time.monotonic()
        view = await self._mgr.run_exec(self.env_id, argv, env={}, timeout=timeout_sec, user="root")
        seconds = time.monotonic() - started
        if view.get("state") == "timed_out":
            result = ExecResult("", f"timed out after {int(timeout_sec)}s", 124)
        else:
            code = view.get("exit_code")
            result = ExecResult(view["stdout"].decode("utf-8", "replace"), view["stderr"].decode("utf-8", "replace"),
                                -1 if code is None else code)
        self._mgr.exec_record({
            "env_id": self.env_id, "phase": self.phase, "kind": self.kind, "t": time.time(),
            "seconds": round(seconds, 3), "command_head": command[:300], "command_bytes": len(command.encode()),
            "argv_bytes": _argv_bytes(argv), "staged": staged, "state": view.get("state"),
            "rc": result.return_code, "stdout_bytes": len(view["stdout"]), "stderr_bytes": len(view["stderr"]),
            "capture_pane": "capture-pane" in command,
        })
        return result

    # Files.
    async def put_bytes(self, remote_path: str, data: bytes, mode: int = 0o644) -> None:
        path = PurePosixPath(remote_path)
        await self.raw_exec(["/bin/mkdir", "-p", str(path.parent)], timeout=60)
        staged = await self._mgr.call("upload_stage", _tar_one(path.name, data, mode))
        await self._mgr.call("copy_in", self.env_id, "main", str(path.parent), staged["stage_id"])

    async def put_tree(self, local: Path, remote_dir: str, exclude_lock: bool = True) -> None:
        remote = PurePosixPath(remote_dir)
        await self.raw_exec(["/bin/mkdir", "-p", str(remote.parent)], timeout=60)
        data = await asyncio.to_thread(_tar_tree, local, remote.name)
        staged = await self._mgr.call("upload_stage", data)
        await self._mgr.call("copy_in", self.env_id, "main", str(remote.parent), staged["stage_id"])

    async def upload(self, local_path: Path, remote_path: str) -> None:
        local = Path(local_path)
        if local.is_dir():
            for child in sorted(local.rglob("*")):
                if child.is_file():
                    await self.upload(child, f"{remote_path}/{child.relative_to(local)}")
            return
        mode = local.stat().st_mode & 0o777
        await self.put_bytes(remote_path, local.read_bytes(), mode or 0o644)

    async def fetch_tar(self, remote_path: str, max_bytes: int = 512 * MIB) -> bytes:
        out = await self._mgr.call("copy_out", self.env_id, "main", remote_path, max_bytes)
        sink = io.BytesIO()
        await self._mgr.call("download_stage", out["stage_id"], sink)
        return sink.getvalue()

    async def download(self, remote_path: str, local_path: Path) -> None:
        try:
            data = await self.fetch_tar(remote_path)
        except Exception as error:  # noqa: BLE001
            if getattr(error, "code", None) in ("invalid", "unsupported") or "No such" in str(error) or "not found" in str(error).lower():
                raise FileNotFoundError(remote_path) from error
            raise
        with tarfile.open(fileobj=io.BytesIO(data)) as archive:
            for member in archive.getmembers():
                if member.isfile():
                    Path(local_path).parent.mkdir(parents=True, exist_ok=True)
                    Path(local_path).write_bytes(archive.extractfile(member).read())
                    return
        raise FileNotFoundError(remote_path)


class RigSandboxManager(SandboxManager):
    """Minimal NEL manager on the RSI v2 client (see the module docstring)."""

    def __init__(self, concurrency: int, cfg: RigConfig, shape: dict | None = None) -> None:
        super().__init__(backend="docker", concurrency=concurrency)
        self.cfg = cfg
        self.shape = shape or {"cpus": 4, "memory_mb": 8192}
        self.wire = _client_module()
        self.client = self.wire.SandboxClient()
        self.live: dict[str, RigSandbox] = {}
        self._handles: dict[str, list] = {}
        self._handle_lock = asyncio.Lock()
        self._records_lock = threading.Lock()
        self.counters = {"pull_quota_retries": 0, "busy_retries": 0, "pulls": 0, "releases": 0}

    # NEL hooks that must not shell out (design R5).
    async def _ensure_pulled(self, image: str) -> None:
        return None

    async def pre_pull(self, specs) -> None:
        return None

    async def provision(self, requests) -> None:
        return None

    def get_transfer_strategy(self):
        from nemo_evaluator.sandbox.transfer import SandboxExecTransfer

        return SandboxExecTransfer()

    def _create(self, spec: SandboxSpec) -> RigSandbox:
        return RigSandbox(spec, self)

    def _sync_cleanup(self) -> None:
        for env_id in list(getattr(self, "live", {})):
            try:
                self.client.env_destroy(env_id)
            except Exception:  # noqa: BLE001
                pass
        if hasattr(self, "live"):
            self.live.clear()

    def _signal_handler(self, signum, frame) -> None:
        logger.info("signal %d: destroying rig envs", signum)
        self._sync_cleanup()
        raise KeyboardInterrupt()

    # Broker calls with B2 and B3 handling.
    def _call_sync(self, name: str, *args, **kwargs):
        delay = 0.5
        for attempt in range(40):
            try:
                return getattr(self.client, name)(*args, **kwargs)
            except Exception as error:  # noqa: BLE001
                code = getattr(error, "code", None)
                if code == "busy" and attempt < 39:
                    self.counters["busy_retries"] += 1
                elif code == "quota" and getattr(error, "field", None) == "max_jobs_running" and attempt < 39:
                    self.counters["pull_quota_retries"] += 1
                else:
                    raise
            time.sleep(delay * (1 + random.random()))
            delay = min(delay * 2, 10)
        raise RuntimeError("unreachable")

    async def call(self, name: str, *args, **kwargs):
        return await asyncio.to_thread(self._call_sync, name, *args, **kwargs)

    async def read_stream(self, exec_id: str, stream: str = "stderr") -> bytes:
        """Everything a (possibly still running) exec wrote so far, in
        1 MiB reads (the broker's per read maximum)."""
        import base64

        offsets = {"stdout": 0, "stderr": 0}
        chunks = []
        while True:
            view = await self.call("exec_wait", exec_id, offsets["stdout"], offsets["stderr"], 0, MIB)
            data = base64.b64decode(view.get(f"{stream}_b64") or b"")
            chunks.append(data)
            offsets["stdout"] = view["stdout_offset"]
            offsets["stderr"] = view["stderr_offset"]
            if offsets[stream] >= view[f"{stream}_total"] or not data:
                return b"".join(chunks)

    async def run_exec(self, env_id, argv, *, env, timeout, user):
        request_id = uuid.uuid4().hex
        exec_id = await self.call("exec_start", env_id, "main", argv, env=env, user=user,
                                  timeout_sec=timeout, merge_stderr=False, request_id=request_id)
        out, err = [], []

        def follow():
            return self.client.follow_exec(
                exec_id, on_output=lambda name, data: (out if name == "stdout" else err).append(data))

        view = await asyncio.to_thread(follow)
        view["stdout"] = b"".join(out)
        view["stderr"] = b"".join(err)
        return view

    # Images.
    def image_for(self, spec: SandboxSpec) -> dict:
        env_dir = spec.environment_dir or ""
        for image in self.cfg.images:
            if spec.image in (image.get("tag"), image.get("ref")) or (
                image.get("task") and f"/{image['task']}/" in env_dir + "/"
            ):
                return image
        raise RuntimeError(f"rig: no pinned image for {spec.image!r} ({env_dir})")

    async def acquire_handle(self, ref: str) -> str:
        async with self._handle_lock:
            entry = self._handles.get(ref)
            if entry is None:
                job = await self.call("image_pull", ref, "missing", uuid.uuid4().hex)
                view = await asyncio.to_thread(self.client.follow_job, job)
                if view["state"] != "succeeded":
                    raise RuntimeError(f"pull of {ref} failed: {view.get('error')}")
                entry = [view["result"]["image"]["handle"], 0]
                self._handles[ref] = entry
                self.counters["pulls"] += 1
            entry[1] += 1
            return entry[0]

    async def release_handle(self, ref: str) -> None:
        async with self._handle_lock:
            entry = self._handles.get(ref)
            if entry is None:
                return
            entry[1] -= 1
            if entry[1] <= 0:
                del self._handles[ref]
                try:
                    await self.call("image_release", entry[0])
                    self.counters["releases"] += 1
                except Exception:  # noqa: BLE001
                    logger.exception("image_release %s failed", entry[0])

    # Records.
    def exec_record(self, record: dict) -> None:
        with self._records_lock:
            with open(self.cfg.records_dir / "execs.jsonl", "a") as stream:
                stream.write(json.dumps(record, sort_keys=True) + "\n")

    def event(self, kind: str, sandbox: RigSandbox, **fields) -> None:
        record = {"event": kind, "t": time.time(), "env_id": sandbox.env_id, "phase": sandbox.phase,
                  "kind": sandbox.kind, **fields}
        with self._records_lock:
            with open(self.cfg.records_dir / "sandboxes.jsonl", "a") as stream:
                stream.write(json.dumps(record, sort_keys=True, default=str) + "\n")
