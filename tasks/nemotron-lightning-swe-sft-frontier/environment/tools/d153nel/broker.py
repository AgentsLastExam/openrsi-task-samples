"""Async wrapper of the RSI v2 sandbox client for the d153 backend.

The public client (``rsi_sandbox_client.SandboxClient``, RSI-Harness
``6ff60ae`` ``src/rsi_harness/integrations/sandbox_client.py:615-1076``) is
synchronous and opens one Unix socket connection per call. ``AsyncBroker``
runs every call on a private thread pool (128 workers per shard process by
default, DESIGN_v3 5.4) and applies one retry policy, so the sandbox
backend, the relay channel and the layer and mirror helpers see the same
semantics:

* ``busy`` (request queue full, or no active slot within 10 s,
  ``sandbox_server.py:172-181``) is retried with jittered backoff. A
  mutation is replayed with the SAME ``request_id``, which the broker
  deduplicates (``sandbox_exec.py:1005-1030``), so a command never runs
  twice (gap B3).
* ``unknown-outcome`` (transport failure of a mutation) is replayed with
  the same ``request_id``; ``infrastructure`` (transport failure of a read)
  is retried.
* ``quota`` on a live count (``max_envs_live``, ``max_jobs_running`` and
  the other live limits, plus the image handle cap) is retried only when
  the caller asks for it (``wait_quota=True``), with a fresh request id
  per attempt (a refused request made nothing). The backend asks for it
  during sandbox start, before any NEL clock runs (gap B2). Budget quotas
  (operations, bytes, ``argv`` over 64 KiB) are never retried.
* ``quota`` with the field ``provider_capacity`` (the bundled harness's
  typed refusal since ``b30cbe3``: the remote provider refused a create for
  its quota, a rate limit or no free capacity, and nothing was made) is
  waited on under the same ``wait_quota=True``, with a fresh request id per
  attempt and backoff from 5 to 60 s, for at most ``capacity_max_sec``
  (900 s) from the first such refusal and never past ``quota_max_sec``. It
  is the Terminal-Bench 2.1 environment's ``capacity_wait`` policy, so both
  phases wait alike.

Every client method is reachable as an awaitable attribute
(``await broker.exec_wait(...)``) or through ``await broker.call(name,
...)``. Higher level helpers follow an exec to its end, pull an image to a
handle, and move files with ``stage_put`` plus ``copy_in`` and
``copy_out`` plus ``stage_get``.

Standard library only; the client module itself is loaded from the
endpoint's ``RSI_SANDBOX_PYTHONPATH`` (or injected by tests).
"""

from __future__ import annotations

import asyncio
import base64
import functools
import hashlib
import io
import os
import random
import sys
import tarfile
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Callable

MIB = 1024 * 1024
MAX_STAGE_BYTES = 16 * MIB
COMMAND_CAP = 64 * 1024
WAIT_SEC = 25
# Client methods that take a request_id: replays reuse it.
REQUEST_ID_METHODS = frozenset({
    "create", "upload", "stage_put", "image_pull", "image_build", "env_create",
    "env_start", "env_stop_service", "exec_start", "copy_in",
})
# Mutations without a request_id: a replay after an unknown outcome repeats
# the call (each of these is idempotent in effect or harmless to repeat).
UNKEYED_MUTATIONS = frozenset({"env_destroy", "exec_kill", "image_release", "job_cancel", "copy_out"})
# Live counts that free up as other sandboxes end (quota fields).
LIVE_QUOTAS = frozenset({
    "max_envs_live", "max_containers_live", "max_cpus_live", "max_memory_mb_live",
    "max_swap_mb_live", "max_disk_mb_live", "max_execs_running", "max_jobs_running",
    "image",
})
# env_create's quota field when the remote provider refused for capacity
# (RSI-Harness ``sandbox_contracts.PROVIDER_CAPACITY`` since b30cbe3).
PROVIDER_CAPACITY = "provider_capacity"
# Backoff of a provider capacity wait: first and longest sleep, seconds.
CAPACITY_RETRY_SEC = (5.0, 60.0)


class BrokerError(Exception):
    """A sandbox broker call failed after the retry policy gave up."""

    def __init__(self, message: str, *, code: str | None = None, field: str | None = None,
                 operation: str | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.field = field
        self.operation = operation


def load_client_module(path: str | None = None):
    """Import ``rsi_sandbox_client`` from the endpoint's directory."""
    path = path or os.environ.get("RSI_SANDBOX_PYTHONPATH")
    if not path:
        raise BrokerError("RSI_SANDBOX_PYTHONPATH is not set", code="unsupported")
    if path not in sys.path:
        sys.path.insert(0, path)
    import rsi_sandbox_client  # noqa: E402

    return rsi_sandbox_client


@dataclass
class ExecOutcome:
    """The end state of one exec, with both streams kept apart."""

    exec_id: str
    state: str
    exit_code: int | None
    reason: str | None
    stdout: bytes
    stderr: bytes
    truncated: bool = False
    killed_by_client: bool = False
    view: dict = field(default_factory=dict)


@dataclass
class PullResult:
    handle: str
    job_id: str
    built_template: bool
    seconds: float
    log_tail: str = ""


def _error_code(error: BaseException) -> tuple[str | None, str | None]:
    return getattr(error, "code", None), getattr(error, "field", None)


def tar_single_file(name: str, data: bytes, mode: int = 0o644) -> bytes:
    """An uncompressed PAX tar with one regular file, owned by root."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w", format=tarfile.PAX_FORMAT) as archive:
        info = tarfile.TarInfo(name)
        info.size = len(data)
        info.mode = mode
        info.mtime = int(time.time())
        archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def tar_tree(root: Path, arcname: str, target) -> None:
    """Write an uncompressed tar of ``root`` (files, directories and
    symlinks only, never a hardlink entry: the broker accepts nothing else)
    into the binary file object ``target``."""
    root = Path(root)
    with tarfile.open(fileobj=target, mode="w", format=tarfile.PAX_FORMAT) as archive:
        def add(path: Path, name: str) -> None:
            info = archive.gettarinfo(str(path), arcname=name)
            info.uid = info.gid = 0
            info.uname = info.gname = ""
            if path.is_symlink():
                info.type = tarfile.SYMTYPE
                info.linkname = os.readlink(path)
                archive.addfile(info)
            elif path.is_dir():
                info.type = tarfile.DIRTYPE
                archive.addfile(info)
                for child in sorted(path.iterdir()):
                    add(child, f"{name}/{child.name}")
            elif path.is_file():
                info.type = tarfile.REGTYPE
                with open(path, "rb") as stream:
                    archive.addfile(info, stream)

        add(root, arcname)


class AsyncBroker:
    """Thread pool backed async facade with the d153 retry policy."""

    def __init__(self, client: Any, *, threads: int = 128, wire: Any = None,
                 busy_max_sec: float = 900.0, replay_max: int = 6,
                 capacity_max_sec: float = 900.0,
                 sleep: Callable[[float], Any] | None = None,
                 clock: Callable[[], float] = time.monotonic,
                 on_event: Callable[[dict], None] | None = None) -> None:
        self.client = client
        self.wire = wire
        self._pool = ThreadPoolExecutor(max_workers=threads, thread_name_prefix="d153-broker")
        self._busy_max_sec = busy_max_sec
        self._replay_max = replay_max
        self._capacity_max_sec = capacity_max_sec
        self._sleep = sleep or asyncio.sleep
        self._clock = clock
        self._on_event = on_event
        self._lock = threading.Lock()
        self.counters: dict[str, int] = {
            "calls": 0, "busy_retries": 0, "replays": 0, "quota_waits": 0, "capacity_waits": 0,
            "pulls": 0, "templates_built": 0, "staged_bytes": 0,
        }

    # Construction.

    @classmethod
    def from_environment(cls, *, threads: int = 128, **options) -> "AsyncBroker":
        """The endpoint the harness bound into this process (socket, token
        and client modules from ``RSI_SANDBOX_*``)."""
        wire = load_client_module()
        return cls(wire.SandboxClient(), threads=threads, wire=wire, **options)

    def close(self) -> None:
        self._pool.shutdown(wait=False, cancel_futures=True)

    # Generic calls.

    def _count(self, name: str, value: int = 1) -> None:
        with self._lock:
            self.counters[name] = self.counters.get(name, 0) + value

    def _event(self, **record) -> None:
        if self._on_event is not None:
            try:
                self._on_event(record)
            except Exception:  # noqa: BLE001 (records never break a call)
                pass

    async def _run(self, fn, *args, **kwargs):
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._pool, functools.partial(fn, *args, **kwargs))

    async def call(self, name: str, *args, wait_quota: bool = False,
                   quota_max_sec: float = 3600.0, on_quota=None, **kwargs):
        """One client call with the retry policy of the module docstring.
        ``on_quota(field)`` (async, optional) may free room before a quota
        wait; when it returns True the call is retried at once."""
        method = getattr(self.client, name)
        keyed = name in REQUEST_ID_METHODS
        if keyed and not kwargs.get("request_id"):
            kwargs["request_id"] = uuid.uuid4().hex
        started = self._clock()
        delay = 0.05
        replays = 0
        capacity_end: float | None = None
        capacity_wait, capacity_longest = CAPACITY_RETRY_SEC
        while True:
            self._count("calls")
            try:
                return await self._run(method, *args, **kwargs)
            except Exception as error:  # noqa: BLE001 (classified below)
                code, field_name = _error_code(error)
                elapsed = self._clock() - started
                if code == "busy" and elapsed < self._busy_max_sec:
                    self._count("busy_retries")
                    self._event(kind="busy", op=name, field=field_name)
                elif code in ("unknown-outcome", "infrastructure") and replays < self._replay_max:
                    replays += 1
                    self._count("replays")
                    self._event(kind="replay", op=name, code=code)
                elif (code == "quota" and wait_quota and field_name in LIVE_QUOTAS
                      and elapsed < quota_max_sec):
                    if keyed:
                        kwargs["request_id"] = uuid.uuid4().hex
                    if on_quota is not None and await on_quota(field_name):
                        self._event(kind="quota_freed", op=name, field=field_name)
                        continue
                    self._count("quota_waits")
                    self._event(kind="quota_wait", op=name, field=field_name)
                    delay = max(delay, 1.0)
                elif code == "quota" and wait_quota and field_name == PROVIDER_CAPACITY:
                    # Nothing was made: wait a bounded time for the provider
                    # to have room, then retry with a new request id.
                    now = self._clock()
                    if capacity_end is None:
                        capacity_end = min(now + self._capacity_max_sec, started + quota_max_sec)
                    if now + capacity_wait > capacity_end:
                        raise BrokerError(
                            f"{name}: quota ({field_name}): the provider had no capacity within "
                            f"{round(now - started, 3)} s of waiting: {error}",
                            code=code, field=field_name, operation=name) from error
                    if keyed:
                        kwargs["request_id"] = uuid.uuid4().hex
                    self._count("capacity_waits")
                    self._event(kind="capacity_wait", op=name, field=field_name, wait=capacity_wait)
                    await self._sleep(capacity_wait)
                    capacity_wait = min(capacity_longest, capacity_wait * 2)
                    continue
                else:
                    raise BrokerError(f"{name}: {code or type(error).__name__} ({field_name}): {error}",
                                      code=code, field=field_name, operation=name) from error
            await self._sleep(delay * (0.5 + random.random()))
            delay = min(delay * 2, 5.0)

    def __getattr__(self, name: str):
        if name.startswith("_"):
            raise AttributeError(name)
        client = self.__dict__.get("client")
        if client is None:
            raise AttributeError(name)
        target = getattr(client, name)
        if not callable(target):
            return target

        async def bound(*args, **kwargs):
            return await self.call(name, *args, **kwargs)

        bound.__name__ = name
        return bound

    # Execs.

    async def start_exec(self, env_id: str, argv: list[str], *, service: str = "main",
                         cwd: str | None = None, env: dict[str, str] | None = None,
                         user: str | None = None, timeout_sec: float | None = None,
                         merge_stderr: bool = False, request_id: str | None = None) -> str:
        """``exec_start``; ``busy`` is replayed with the same request id."""
        return await self.call(
            "exec_start", env_id, service, list(argv), cwd=cwd, env=dict(env or {}), user=user,
            timeout_sec=timeout_sec, merge_stderr=merge_stderr,
            request_id=request_id or uuid.uuid4().hex, wait_quota=True, quota_max_sec=600.0,
        )

    async def follow(self, exec_id: str, *, timeout_sec: float | None = None,
                     kill_grace_sec: float = 60.0, on_output=None) -> ExecOutcome:
        """Read an exec to its end with uncharged ``exec_wait`` long polls,
        keeping stdout and stderr apart. If the broker has not ended the
        exec ``kill_grace_sec`` after its own timeout, the process group is
        killed (``exec_kill`` scope group) as a client side backstop."""
        offsets = [0, 0]
        chunks: tuple[list[bytes], list[bytes]] = ([], [])
        started = self._clock()
        killed = False
        idle = 0
        while True:
            view = await self.call("exec_wait", exec_id, offsets[0], offsets[1], WAIT_SEC, MIB)
            progressed = False
            for index, name in enumerate(("stdout", "stderr")):
                data = base64.b64decode(view.get(name + "_b64") or b"")
                if data:
                    chunks[index].append(data)
                    progressed = True
                    if on_output is not None:
                        on_output(name, data)
                new_offset = view.get(name + "_offset", offsets[index])
                progressed = progressed or new_offset != offsets[index]
                offsets[index] = new_offset
            state = view.get("state")
            if state != "running":
                done = offsets == [view.get("stdout_total", offsets[0]), view.get("stderr_total", offsets[1])]
                idle = 0 if progressed else idle + 1
                if done or idle >= 3:
                    return ExecOutcome(
                        exec_id=exec_id, state=state, exit_code=view.get("exit_code"),
                        reason=view.get("reason"), stdout=b"".join(chunks[0]), stderr=b"".join(chunks[1]),
                        truncated=bool(view.get("truncated") or view.get("stdout_truncated")
                                       or view.get("stderr_truncated")),
                        killed_by_client=killed,
                        view={k: v for k, v in view.items() if not k.endswith("_b64")},
                    )
            elif (timeout_sec is not None and not killed
                  and self._clock() - started > timeout_sec + kill_grace_sec):
                killed = True
                self._event(kind="client_kill", exec_id=exec_id)
                try:
                    await self.call("exec_kill", exec_id, "KILL", "group")
                except BrokerError:
                    pass

    async def run(self, env_id: str, argv: list[str], **options) -> ExecOutcome:
        """Start an exec and follow it to its end."""
        timeout = options.get("timeout_sec")
        exec_id = await self.start_exec(env_id, argv, **options)
        return await self.follow(exec_id, timeout_sec=timeout)

    # Images.

    async def pull(self, ref: str, *, policy: str = "missing", quota_max_sec: float = 3600.0,
                   on_quota=None) -> PullResult:
        """``image_pull`` to a handle; a refusal at the job cap (B2) or at the
        handle cap waits for room before any clock starts."""
        started = self._clock()
        job_id = await self.call("image_pull", ref, policy, wait_quota=True, quota_max_sec=quota_max_sec,
                                 on_quota=on_quota)
        logs: list[str] = []
        offset = 0
        while True:
            view = await self.call("job_wait", job_id, offset, WAIT_SEC)
            if view.get("log"):
                logs.append(view["log"])
            offset = view.get("next_offset", offset)
            if view.get("state") not in ("queued", "running") and not view.get("log"):
                break
        text = "".join(logs)
        if view.get("state") != "succeeded":
            raise BrokerError(f"image_pull {ref}: {view.get('state')}: {view.get('error')}",
                              code="pull", operation="image_pull")
        handle = ((view.get("result") or {}).get("image") or {}).get("handle")
        if not handle:
            raise BrokerError(f"image_pull {ref}: no handle in the job result", code="pull",
                              operation="image_pull")
        built = "building template" in text
        self._count("pulls")
        if built:
            self._count("templates_built")
        return PullResult(handle=handle, job_id=job_id, built_template=built,
                          seconds=round(self._clock() - started, 3), log_tail=text[-2000:])

    # Files.

    async def stage(self, source) -> str:
        """Stage bytes or a binary file object in frames of at most 16 MiB
        (``stage_put``; each frame keeps its request id across replays) and
        return the stage id."""
        stream = io.BytesIO(bytes(source)) if isinstance(source, (bytes, bytearray)) else source

        def digest_of() -> tuple[str, int]:
            stream.seek(0)
            sha = hashlib.sha256()
            total = 0
            for chunk in iter(lambda: stream.read(MIB), b""):
                sha.update(chunk)
                total += len(chunk)
            stream.seek(0)
            return sha.hexdigest(), total

        digest, total = await self._run(digest_of)
        stage_id, offset = None, 0
        chunk = await self._run(stream.read, MAX_STAGE_BYTES)
        while True:
            following = await self._run(stream.read, MAX_STAGE_BYTES)
            final = not following
            result = await self.call("stage_put", chunk, stage_id=stage_id, offset=offset, final=final,
                                     sha256=digest if final else None)
            stage_id, offset = result["stage_id"], offset + len(chunk)
            if final:
                self._count("staged_bytes", total)
                return stage_id
            chunk = following

    async def put_tar(self, env_id: str, dest_dir: str, source, *, service: str = "main") -> None:
        """Stage an uncompressed tar (bytes or a binary file object), then
        ``copy_in`` it under ``dest_dir`` (missing ancestors are made by the
        E2B copy script)."""
        stage_id = await self.stage(source)
        await self.call("copy_in", env_id, service, dest_dir, stage_id)

    async def put_file(self, env_id: str, remote_path: str, data: bytes, *, mode: int = 0o644,
                       service: str = "main") -> None:
        path = PurePosixPath(remote_path)
        await self.put_tar(env_id, str(path.parent), tar_single_file(path.name, data, mode), service=service)

    async def put_path(self, env_id: str, local: Path, remote_path: str, *, service: str = "main",
                       file_mode: int | None = 0o644) -> None:
        """Upload a local file or tree to ``remote_path`` in one stage."""
        local = Path(local)
        remote = PurePosixPath(remote_path)
        with tempfile.TemporaryFile() as spool:
            if local.is_dir():
                tar_tree(local, remote.name, spool)
            else:
                with tarfile.open(fileobj=spool, mode="w", format=tarfile.PAX_FORMAT) as archive:
                    info = tarfile.TarInfo(remote.name)
                    info.size = local.stat().st_size
                    info.mode = file_mode if file_mode is not None else local.stat().st_mode & 0o777
                    info.mtime = int(local.stat().st_mtime)
                    with open(local, "rb") as stream:
                        archive.addfile(info, stream)
            await self.put_tar(env_id, str(remote.parent), spool, service=service)

    async def fetch_tar(self, env_id: str, remote_path: str, target, *, max_bytes: int = 512 * MIB,
                        service: str = "main") -> int:
        """``copy_out`` of a path, read with ``stage_get`` into ``target``."""
        out = await self.call("copy_out", env_id, service, remote_path, max_bytes)
        offset = 0
        while True:
            chunk = await self.call("stage_get", out["stage_id"], offset, MAX_STAGE_BYTES)
            if not chunk:
                return offset
            target.write(chunk)
            offset += len(chunk)
