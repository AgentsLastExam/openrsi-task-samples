"""Judge side of the model only relay, protocol d153r/2 (DESIGN_v3 5.5, I2).

One ``RelayChannel`` per SWE-V agent sandbox, an asyncio task in the shard
process. It reads relayd's frames with uncharged ``exec_wait`` long polls
(25 s), rebuilds each request body from its delta and checks length and
sha256, checks the path (``POST /s/<own session>/...`` only), posts the
exact bytes (request line, the client's header lines, body) to the shard's
NeMo Evaluator proxy on ``127.0.0.1:<P>`` without a client timeout (the
proxy enforces 3600 s, and so does OpenHands), reads the complete response
and sends it down: option A, one ``relayd.py put`` exec with the
compressed message in ``$D153_MSG`` (at most 48,750 B); option B above
that, ``stage_put`` plus ``copy_in`` into the drop directory, confirmed by
relayd's ACK frame.

Also here: CANCEL (OpenHands closed its connection first) closes the proxy
connection, the event the reference's tunnel produced; a sequence gap asks
relayd for a RESEND from its ring; after a SPILL frame the uplink is read
from ``relayd.py tail`` execs, each at most 15 MiB, under the broker's
16 MiB per stream cap; when the relayd exec ends while the channel is open
(the agent is root and can kill it), a new relayd starts on the same port
at once and in flight calls are lost (OpenHands retries them by itself).

Transit is measured on the Judge clock only: from the REQ frame's arrival
to the proxy request, plus from the complete proxy response to the
delivery confirmation. relayd also reports, on its own clock, the time
from reading a request to writing its answer; that number is report only.

``broker``: either an object whose client method names are coroutine
functions (``d153nel.broker.AsyncBroker``) or the synchronous
``rsi_sandbox_client.SandboxClient``, whose calls then run on a private
thread pool with ``busy`` replayed under the same request id.
"""

from __future__ import annotations

import asyncio
import base64
import concurrent.futures
import contextlib
import functools
import inspect
import io
import logging
import random
import secrets
import tarfile
import time
import uuid
from collections import Counter, deque
from pathlib import Path
from urllib.parse import urlsplit

from . import frames as F

LOG = logging.getLogger("d153.relay")
HERE = Path(__file__).resolve().parent

DEFAULT_PYTHON = "/opt/miniconda3/bin/python3.11"
DEFAULT_DIR = "/opt/d153"
DEFAULT_RELAYD = DEFAULT_DIR + "/relayd.py"
DEFAULT_RUN_DIR = DEFAULT_DIR + "/run"
SERVICE = "main"
READ_MAX = 1024 * 1024  # exec_wait returns at most 1 MiB per call
HELD_MAX_BYTES = 32 * F.MIB
RESEND_EVERY = 3.0
RESEND_TRIES = 5
# Faults of one kind passed on to ``on_fault`` and the log; later ones of
# that kind are only counted (frames come from a sandbox whose agent is
# root, so their number must not size the Judge's records).
FAULT_REPORTS_PER_KIND = 20

_POOL: concurrent.futures.ThreadPoolExecutor | None = None


def _pool() -> concurrent.futures.ThreadPoolExecutor:
    """Long polls must not starve the event loop's default executor."""
    global _POOL
    if _POOL is None:
        _POOL = concurrent.futures.ThreadPoolExecutor(max_workers=256, thread_name_prefix="d153-relay")
    return _POOL


def relay_files() -> dict:
    """The two files relayd needs in the sandbox, by name."""
    return {name: (HERE / name).read_bytes() for name in ("relayd.py", "frames.py")}


def relay_tar() -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w", format=tarfile.PAX_FORMAT) as archive:
        for name, data in sorted(relay_files().items()):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = 0o644
            info.mtime = 0
            archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def parse_session_url(url: str) -> tuple:
    """``(host, port, sid)`` of a NEL session URL ``http://H:P/s/<sid>``."""
    parts = urlsplit(url)
    match = F.SESSION_RE.match(parts.path.rstrip("/") or "/")
    if parts.scheme != "http" or not parts.port or not match:
        raise ValueError(f"not a session URL: {url!r}")
    return parts.hostname, parts.port, match.group(1)


class RelayError(Exception):
    pass


class BrokerOps:
    """Async calls on either broker flavour (see the module docstring)."""

    def __init__(self, broker, executor=None) -> None:
        self.broker = broker
        self.executor = executor

    async def call(self, name: str, *args, **kwargs):
        method = getattr(self.broker, name)
        if inspect.iscoroutinefunction(method):
            return await method(*args, **kwargs)
        loop = asyncio.get_running_loop()
        delay = 0.05
        started = time.monotonic()
        while True:
            try:
                return await loop.run_in_executor(self.executor or _pool(),
                                                  functools.partial(method, *args, **kwargs))
            except Exception as error:  # noqa: BLE001 (busy is replayed, the rest raised)
                if getattr(error, "code", None) != "busy" or time.monotonic() - started > 900:
                    raise
            await asyncio.sleep(delay * (0.5 + random.random()))
            delay = min(delay * 2, 5.0)


class _Reader:
    """One exec whose stdout carries frames (the relayd exec or a tail)."""

    def __init__(self, exec_id: str, kind: str, base: int = 0) -> None:
        self.exec_id = exec_id
        self.kind = kind
        self.base = base           # spill file offset where a tail started
        self.out = 0
        self.err = 0
        self.ended = False
        self.state = "running"
        self.exit_code = None
        self.truncated = False
        self.retired = False       # a restart is replacing this exec: its end is no fault
        self.stderr_tail = b""
        self.splitter = F.LineSplitter()


class _Call:
    __slots__ = ("rid", "req", "t_frame", "t_sent", "t_resp", "task", "phase")

    def __init__(self, rid: int, req, t_frame: float) -> None:
        self.rid = rid
        self.req = req
        self.t_frame = t_frame
        self.t_sent = self.t_resp = None
        self.task = None
        self.phase = "proxy"


class RelayChannel:
    """Judge half of one relay (interface I2)."""

    def __init__(self, broker, env_id: str, exec_id: str | None, proxy_url: str, sid: str, *,
                 port: int | None = None, service: str = SERVICE, python: str = DEFAULT_PYTHON,
                 relayd: str = DEFAULT_RELAYD, run_dir: str = DEFAULT_RUN_DIR, a_max: int = F.A_MAX,
                 rotate_at: int | None = None, tail_limit: int = F.TAIL_LIMIT, heartbeat: float | None = None,
                 keepalive: float | None = None, executor=None, on_fault=None, max_restarts: int = 100,
                 poll_sec: float = 25.0, put_timeout: int = 60, ack_timeout: float = 120.0) -> None:
        parts = urlsplit(proxy_url)
        if parts.scheme != "http" or not parts.port:
            raise ValueError(f"proxy URL must be http://host:port, got {proxy_url!r}")
        if not F.SESSION_RE.match(f"/s/{sid}"):
            raise ValueError("bad session id")
        self.ops = BrokerOps(broker, executor)
        self.env_id = env_id
        self.proxy_host = parts.hostname
        self.proxy_port = parts.port
        self.port = port or parts.port
        self.sid = sid
        self.service = service
        self.python = python
        self.relayd = relayd
        self.run_dir = run_dir
        self.a_max = a_max
        self.rotate_at = rotate_at
        self.tail_limit = tail_limit
        self.heartbeat = heartbeat
        self.keepalive = keepalive
        self.on_fault = on_fault
        self.max_restarts = max_restarts
        self.poll_sec = poll_sec
        self.put_timeout = put_timeout
        self.ack_timeout = ack_timeout
        self.ready = asyncio.Event()
        self.closed = False
        self.faults: list = []
        self.fault_counts: Counter = Counter()
        self.counts: Counter = Counter()
        self.transit: list = []
        self.proxy_seconds: list = []
        self.relayd_overhead: list = []
        self.census: Counter = Counter()
        self.hello: dict | None = None
        self.heartbeat_seen: dict = {}
        self._calls: dict = {}
        self._acks: dict = {}
        self._tasks: set = set()
        self._restart_lock = asyncio.Lock()
        self._last_restart = 0.0
        self._restart_delay = 0.0
        self._gap_hook = 0
        self._proxy_by_rid: dict = {}
        self._relayd_by_rid: dict = {}
        self._reset(exec_id)

    # Construction helpers.

    @classmethod
    async def launch(cls, broker, env_id: str, proxy_url: str, sid: str, *, install: bool = True,
                     **options) -> "RelayChannel":
        """Copy relayd in (optional), start it, and return the channel; the
        caller runs ``channel.run()`` as a task and may ``await
        channel.wait_ready()``."""
        channel = cls(broker, env_id, None, proxy_url, sid, **options)
        if install:
            await channel.install()
        channel._reset(await channel._start_relayd())
        return channel

    async def install(self) -> None:
        """relayd.py and frames.py into the directory of ``self.relayd``
        (one stage plus one copy_in)."""
        dest = self.relayd.rsplit("/", 1)[0] or "/"
        staged = await self.ops.call("upload_stage", relay_tar())
        try:
            await self.ops.call("copy_in", self.env_id, self.service, dest, staged["stage_id"],
                                request_id=uuid.uuid4().hex)
        except Exception as error:  # noqa: BLE001 (a missing directory on backends that do not create it)
            if getattr(error, "code", None) != "invalid":
                raise
            await self._run_short(["/bin/mkdir", "-p", dest], timeout=60)
            staged = await self.ops.call("upload_stage", relay_tar())
            await self.ops.call("copy_in", self.env_id, self.service, dest, staged["stage_id"],
                                request_id=uuid.uuid4().hex)
        self.counts["control_ops"] += 2

    async def wait_ready(self, timeout: float = 60.0) -> dict:
        await asyncio.wait_for(self.ready.wait(), timeout)
        return dict(self.hello or {})

    async def idle(self, timeout: float = 60.0) -> bool:
        """Wait until no call is in flight (each delivery confirmed or given
        up); stats read after this include every answered call."""
        end = time.monotonic() + timeout
        while self._calls or any(not task.done() for task in self._tasks):
            if time.monotonic() > end:
                return False
            await asyncio.sleep(0.05)
        return True

    # State.

    def _reset(self, exec_id: str | None) -> None:
        self.exec_id = exec_id
        self._run = _Reader(exec_id, "run") if exec_id else None
        self._tail: _Reader | None = None
        self._tail_next = 0          # spill file offset the next tail starts at
        self._tail_not_before = 0.0  # back off after a tail that did not stop at its limit
        self._expected = 1
        self._held: dict = {}
        self._held_bytes = 0
        self._history: deque = deque(maxlen=F.HISTORY)
        self._parts: dict = {}
        self._resend_at = 0.0
        self._resend_from = 0
        self._resend_tries = 0
        self._spill = False
        self.ready.clear()
        self.hello = None

    def fault(self, kind: str, **detail) -> None:
        record = {"kind": kind, "t": time.time(), "env_id": self.env_id, "sid": self.sid, **detail}
        self.counts["faults"] += 1
        self.fault_counts[kind] += 1
        if len(self.faults) < 200:
            self.faults.append(record)
        if self.fault_counts[kind] > FAULT_REPORTS_PER_KIND:
            return  # counted in stats() only
        if self.fault_counts[kind] == FAULT_REPORTS_PER_KIND:
            record["further_reports_suppressed"] = True
        LOG.warning("relay fault %s: %s", kind, detail)
        if self.on_fault is not None:
            try:
                self.on_fault(record)
            except Exception:  # noqa: BLE001 (records never break the relay)
                LOG.exception("on_fault failed")

    def stats(self) -> dict:
        """Interface I2 plus the counters behind it (seconds, bytes)."""
        def q(values, p):
            value = F.percentile(values, p)
            return None if value is None else round(value, 4)

        return {
            "calls": self.counts["calls"],
            "transit_p50": q(self.transit, 50), "transit_p95": q(self.transit, 95),
            "restarts": self.counts["restarts"],
            "uplink_bytes": self.counts["uplink_bytes"],
            "downlink_ops": self.counts["downlink_ops"],
            "option_a": self.counts["option_a"], "option_b": self.counts["option_b"],
            "cancels": self.counts["cancels"], "resends": self.counts["resends"], "gaps": self.counts["gaps"],
            "aborts": self.counts["aborts"], "spills": self.counts["spills"], "tails": self.counts["tails"],
            "local": self.counts["local"], "refused": self.counts["refused"],
            "bad_lines": self.counts["bad_lines"], "faults": self.counts["faults"],
            "control_ops": self.counts["control_ops"],
            "proxy_p50": q(self.proxy_seconds, 50), "proxy_p95": q(self.proxy_seconds, 95),
            "relayd_overhead_p50": q(self.relayd_overhead, 50), "relayd_overhead_p95": q(self.relayd_overhead, 95),
            "census": {f"{m} {t} {s}": n for (m, t, s), n in sorted(self.census.items())},
            "fault_kinds": dict(sorted(self.fault_counts.items())),
            "relayd": dict(self.heartbeat_seen),
        }

    # Relayd processes.

    def _run_argv(self) -> list:
        argv = [self.python, "-I", "-S", self.relayd, "run", "--port", str(self.port), "--sid", self.sid,
                "--run-dir", self.run_dir]
        if self.rotate_at is not None:
            argv += ["--rotate-at", str(self.rotate_at)]
        if self.heartbeat is not None:
            argv += ["--heartbeat", str(self.heartbeat)]
        if self.keepalive is not None:
            argv += ["--keepalive", str(self.keepalive)]
        return argv

    async def _start_relayd(self) -> str:
        exec_id = await self.ops.call("exec_start", self.env_id, self.service, self._run_argv(),
                                      user="root", timeout_sec=None, merge_stderr=False,
                                      request_id=uuid.uuid4().hex)
        self.counts["control_ops"] += 1
        return exec_id

    async def _start_tail(self, offset: int) -> None:
        pid = (self.hello or {}).get("pid") or 0
        argv = [self.python, "-I", "-S", self.relayd, "tail", "--offset", str(offset), "--limit",
                str(self.tail_limit), "--pid", str(pid), "--run-dir", self.run_dir]
        exec_id = await self.ops.call("exec_start", self.env_id, self.service, argv, user="root",
                                      timeout_sec=None, merge_stderr=False, request_id=uuid.uuid4().hex)
        self.counts["tails"] += 1
        self.counts["control_ops"] += 1
        self._tail = _Reader(exec_id, "tail", base=offset)

    async def _run_short(self, argv: list, *, env: dict | None = None, timeout: int = 60):
        """Start an exec and follow it to its end; returns the final view."""
        exec_id = await self.ops.call("exec_start", self.env_id, self.service, argv, env=env or {},
                                      user="root", timeout_sec=timeout, merge_stderr=True,
                                      request_id=uuid.uuid4().hex)
        offsets = [0, 0]
        while True:
            view = await self.ops.call("exec_wait", exec_id, offsets[0], offsets[1], 25, READ_MAX)
            offsets = [view["stdout_offset"], view["stderr_offset"]]
            if view["state"] != "running" and offsets == [view["stdout_total"], view["stderr_total"]]:
                return view

    async def _kill(self, reader: _Reader | None) -> None:
        if reader is None or reader.ended:
            return
        with contextlib.suppress(Exception):
            await self.ops.call("exec_kill", reader.exec_id, "KILL", "group")
            self.counts["control_ops"] += 1
        end = time.monotonic() + 15
        while time.monotonic() < end:
            try:
                view = await self.ops.call("exec_wait", reader.exec_id, reader.out, reader.err, 2, READ_MAX)
            except Exception:  # noqa: BLE001
                break
            reader.out, reader.err = view["stdout_offset"], view["stderr_offset"]
            if view["state"] != "running":
                break
        reader.ended = True

    # Main loop.

    async def run(self) -> dict:
        """Serve until ``close()``; returns ``stats()``."""
        if self._run is None:
            self._reset(await self._start_relayd())
        backoff = 1.0
        try:
            while not self.closed:
                try:
                    await self._pump()
                    backoff = 1.0
                except asyncio.CancelledError:
                    raise
                except Exception as error:  # noqa: BLE001 (broker trouble: retried, then a restart)
                    if self.closed:
                        break
                    self.fault("pump", error=f"{type(error).__name__}: {error}"[:500])
                    await asyncio.sleep(backoff)
                    backoff = min(backoff * 2, 30.0)
                    with contextlib.suppress(Exception):
                        current = self._run
                        if current is not None and await self._exec_gone(current):
                            await self.restart(current)
        finally:
            self._abort_calls("closed")
        return self.stats()

    async def _exec_gone(self, reader: _Reader) -> bool:
        try:
            view = await self.ops.call("exec_wait", reader.exec_id, reader.out, reader.err, 0, 1)
        except Exception as error:  # noqa: BLE001
            return getattr(error, "code", None) in ("not_found", "invalid")
        return view["state"] != "running"

    async def _read(self, reader: _Reader, wait: float) -> None:
        view = await self.ops.call("exec_wait", reader.exec_id, reader.out, reader.err, wait, READ_MAX)
        data = base64.b64decode(view["stdout_b64"])
        err = base64.b64decode(view["stderr_b64"])
        reader.out, reader.err = view["stdout_offset"], view["stderr_offset"]
        reader.state, reader.exit_code = view["state"], view.get("exit_code")
        if err:
            reader.stderr_tail = (reader.stderr_tail + err)[-4096:]
        if view.get("truncated") and not reader.truncated:
            reader.truncated = True
            self.fault("uplink_truncated", reader=reader.kind)
        reader.ended = (view["state"] != "running" and reader.out >= view["stdout_total"]
                        and reader.err >= view["stderr_total"])
        if data:
            self.counts["uplink_bytes"] += len(data)
            for line in reader.splitter.feed(data):
                if self._gap_hook and line.startswith(b"R2 ") and F.frame_type_of(line) == "REQ":
                    self._gap_hook -= 1  # test hook: lose this frame as a stream reattach would
                    continue
                self._on_line(line)
        if reader.splitter.dropped_bytes:
            self.counts["bad_lines"] += 1
            reader.splitter.dropped_bytes = 0

    async def _pump(self) -> None:
        run = self._run
        tail = self._tail
        if self._spill and tail is not None:
            await self._read(tail, min(self.poll_sec, 5.0))
            if not run.ended and run is self._run:
                await self._read(run, 0)
        else:
            await self._read(run, self.poll_sec)
        if run is not self._run or self.closed:
            return  # restarted or closed meanwhile
        if self._tail is not None and self._tail.ended:
            # A tail stops at its byte limit (exit 0) and the next one starts
            # where it stopped. Any other end (3: relayd is gone) waits a
            # second; the relayd exec end below handles a dead relayd.
            finished, self._tail = self._tail, None
            self._tail_next = finished.base + finished.out
            if finished.exit_code != 0:
                self._tail_not_before = time.monotonic() + 1.0
        if self._spill and self._tail is None and not run.ended and time.monotonic() >= self._tail_not_before:
            await self._start_tail(self._tail_next)
        await self._gap_check()
        if run is not self._run or self.closed:
            return
        if run.ended and not run.retired:
            if self._tail is not None and not self._tail.ended:
                await self._read(self._tail, 0)
            self.fault("relayd_exit", state=run.state, exit_code=run.exit_code,
                       stderr=run.stderr_tail.decode("utf-8", "replace")[-1000:])
            await self.restart(run)

    # Frames.

    def _on_line(self, line: bytes) -> None:
        try:
            frame = F.decode_line(line)
        except F.FrameError:
            self.counts["bad_lines"] += 1
            return
        if frame.type == "SPILL":
            self._spill = True  # switch at once: the frames after it are in the spill file
        if frame.seq < self._expected:
            return
        if frame.seq > self._expected:
            if frame.seq not in self._held and self._held_bytes + len(frame.payload) <= HELD_MAX_BYTES:
                self._held[frame.seq] = frame
                self._held_bytes += len(frame.payload)
            return
        self._process(frame)
        self._expected += 1
        while self._expected in self._held:
            held = self._held.pop(self._expected)
            self._held_bytes -= len(held.payload)
            self._process(held)
            self._expected += 1

    async def _gap_check(self) -> None:
        if not self._held:
            self._resend_tries = 0
            return
        now = time.monotonic()
        if self._resend_from != self._expected:
            self._resend_from, self._resend_tries, self._resend_at = self._expected, 0, 0.0
            self.counts["gaps"] += 1
        if now - self._resend_at < RESEND_EVERY:
            return
        if self._resend_tries >= RESEND_TRIES:
            self.fault("gap_unrecoverable", expected=self._expected, held=min(self._held))
            await self.restart(self._run)
            return
        self._resend_tries += 1
        self._resend_at = now
        self.counts["resends"] += 1
        self._spawn(self._put(0, F.resend_msg(self._expected)))

    def _process(self, frame) -> None:
        kind = frame.type
        if kind == "REQ":
            self._on_req(frame)
            return
        try:
            value = frame.json()
        except F.FrameError:
            self.counts["bad_lines"] += 1
            return
        if kind == "HELLO":
            if value.get("port") != self.port or value.get("sid") != self.sid or value.get("proto") != F.PROTOCOL:
                self.fault("hello_mismatch", hello=value)
            self.hello = value
            self.ready.set()
        elif kind == "CANCEL":
            self._on_cancel(frame.id)
        elif kind == "ACK":
            future = self._acks.get(frame.id)
            if future is not None and not future.done():
                future.set_result(value)
        elif kind == "STAT":
            self._on_stat(frame.id, value)
        elif kind == "SPILL":
            self.counts["spills"] += 1
        elif kind == "BYE":
            self.counts["byes"] += 1
            if value.get("why") not in ("stop",):
                self.fault("relayd_bye", bye=value)

    def _on_stat(self, fid: str, value: dict) -> None:
        event = value.get("ev")
        if event == "hb":
            self.heartbeat_seen = {k: v for k, v in value.items() if k != "ev" and isinstance(v, int)}
        elif event in ("local", "refused"):
            self.counts[event] += 1
            target = str(value.get("target", ""))
            match = F.SESSION_RE.match(target.split("?", 1)[0])
            if match:
                target = target.replace(match.group(1), "<own>" if match.group(1) == self.sid else "<other>", 1)
            if len(self.census) < 500:
                self.census[(str(value.get("method", ""))[:16], target[:200], value.get("status"))] += 1
        elif event == "done":
            if isinstance(value.get("ms"), (int, float)):
                self._pair(fid, relayd=value["ms"] / 1000.0)
        elif event == "resend_miss":
            self.fault("resend_miss", stat=value)
            self._spawn(self.restart(self._run))
        elif event in ("drop_bad", "drop_rejected"):
            self.counts[event] += 1

    def _on_req(self, frame) -> None:
        try:
            rid, part, parts = F.parse_part_id(frame.id)
        except (F.FrameError, ValueError):
            self.fault("req_id", id=frame.id)
            return
        if parts > 1:
            chunks = self._parts.setdefault(rid, [])
            if part != len(chunks):
                self._parts.pop(rid, None)
                self.fault("req_parts", rid=rid, part=part)
                return
            chunks.append(frame.payload)
            if part + 1 < parts:
                return
            payload = b"".join(self._parts.pop(rid))
        else:
            payload = frame.payload
        try:
            req = F.decode_req(rid, payload, dict(self._history))
        except F.FrameError as error:
            self.fault("req_decode", rid=rid, error=str(error))
            self._spawn(self.restart(self._run))
            return
        self._history.append((rid, req.body))
        if F.forward_session(req.method, req.target) != self.sid or req.version not in ("HTTP/1.1", "HTTP/1.0"):
            self.fault("req_refused", rid=rid, method=req.method[:16], target=req.target[:200])
            return
        if rid in self._calls:
            self.fault("req_duplicate", rid=rid)
            return
        call = _Call(rid, req, time.monotonic())
        self._calls[rid] = call
        call.task = self._spawn(self._serve(call))
        # A CANCEL in the same read can cancel the task before its first
        # step, when ``_serve``'s own ``finally`` never runs.
        call.task.add_done_callback(lambda _task, call=call: self._forget(call))

    def _on_cancel(self, fid: str) -> None:
        try:
            rid = int(fid)
        except ValueError:
            return
        call = self._calls.get(rid)
        self.counts["cancels"] += 1
        if call is not None and call.phase == "proxy" and call.task is not None:
            call.task.cancel()

    # One call.

    def _spawn(self, coro) -> asyncio.Task:
        task = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def _serve(self, call: _Call) -> None:
        req = call.req
        try:
            try:
                call.t_sent = time.monotonic()
                status_line, headers, body = await self._http(req)
                call.t_resp = time.monotonic()
            except asyncio.CancelledError:
                return
            except Exception as error:  # noqa: BLE001 (the client sees a dropped connection, as directly)
                call.phase = "deliver"
                self.counts["aborts"] += 1
                self.fault("proxy_error", rid=call.rid, error=f"{type(error).__name__}: {error}"[:300])
                await self._deliver(call.rid, F.abort_msg(call.rid, type(error).__name__))
                return
            call.phase = "deliver"
            lines = F.framed_headers(headers, status_line, len(body))
            via = await self._deliver(call.rid, F.response_msg(call.rid, status_line, lines, body))
            if via is None:
                return
            t_conf = time.monotonic()
            self.counts["calls"] += 1
            self.counts["option_" + via.lower()] += 1
            self.transit.append((call.t_sent - call.t_frame) + (t_conf - call.t_resp))
            self.proxy_seconds.append(call.t_resp - call.t_sent)
            self._pair(str(call.rid), proxy=call.t_resp - call.t_sent)
        finally:
            self._forget(call)

    def _forget(self, call: _Call) -> None:
        """Drop ``call`` from the open calls, never a newer call that a new
        relayd numbered with the same id."""
        if self._calls.get(call.rid) is call:
            del self._calls[call.rid]

    def _pair(self, rid: str, *, proxy: float | None = None, relayd: float | None = None) -> None:
        """relayd's own request to answer time (sandbox clock, report only)
        minus the proxy time (Judge clock): the relay's added time as relayd
        sees it. Either half may arrive first."""
        mine, other = (self._proxy_by_rid, self._relayd_by_rid) if proxy is not None else (
            self._relayd_by_rid, self._proxy_by_rid)
        value = proxy if proxy is not None else relayd
        if rid in other:
            seen = other.pop(rid)
            total, upstream = (seen, value) if proxy is not None else (value, seen)
            self.relayd_overhead.append(max(0.0, total - upstream))
            return
        mine[rid] = value
        while len(mine) > 256:
            mine.pop(next(iter(mine)))

    async def _http(self, req) -> tuple:
        reader, writer = await asyncio.open_connection(self.proxy_host, self.proxy_port, limit=F.MAX_LINE)
        try:
            writer.write(F.request_bytes(req.method, req.target, req.version, req.headers, req.body))
            await writer.drain()
            return await read_response(reader, req.method)
        finally:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()

    async def _deliver(self, rid: int, blob: bytes) -> str | None:
        """Option A, else B; one more try of B; None when undeliverable."""
        if len(blob) <= self.a_max and self._put_fits(rid, blob):
            code = await self._put(rid, blob)
            if code == 0:
                return "A"
            if code == 2:  # relayd refused it: the client is gone (CANCEL) or the id is stale
                return None
            if self._run is not None and self._run.ended:
                return None
        for _ in range(2):
            if await self._drop(rid, blob):
                return "B"
            if self._run is None or self._run.ended or self.closed:
                break
        self.fault("undeliverable", rid=rid, bytes=len(blob))
        return None

    def _put_argv(self, rid: int) -> list:
        return [self.python, "-I", "-S", self.relayd, "put", "--id", str(rid), "--run-dir", self.run_dir]

    def _put_fits(self, rid: int, blob: bytes) -> bool:
        argv = self._put_argv(rid)
        size = sum(len(a.encode()) for a in argv) + len(F.MSG_ENV) + 4 * ((len(blob) + 2) // 3)
        return size <= F.COMMAND_CAP

    async def _put(self, rid: int, blob: bytes) -> int:
        try:
            view = await self._run_short(self._put_argv(rid), env={F.MSG_ENV: base64.b64encode(blob).decode()},
                                         timeout=self.put_timeout)
        except Exception as error:  # noqa: BLE001
            self.fault("put_failed", rid=rid, error=f"{type(error).__name__}: {error}"[:300])
            return -1
        finally:
            self.counts["downlink_ops"] += 1
        code = view.get("exit_code")
        return code if isinstance(code, int) else -1

    async def _drop(self, rid: int, blob: bytes) -> bool:
        name = f"resp-{rid}-{secrets.token_hex(4)}"
        digest = F.sha256(blob).encode() + b"\n"
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w", format=tarfile.PAX_FORMAT) as archive:
            for member, data in ((name + ".z", blob), (name + ".ok", digest)):  # data first, marker last
                info = tarfile.TarInfo(member)
                info.size = len(data)
                info.mode = 0o600
                info.mtime = int(time.time())
                archive.addfile(info, io.BytesIO(data))
        future = asyncio.get_running_loop().create_future()
        self._acks[str(rid)] = future
        try:
            data = buffer.getvalue()
            staged = await self.ops.call("upload_stage", data)
            self.counts["downlink_ops"] += max(1, -(-len(data) // (16 * F.MIB)))
            await self.ops.call("copy_in", self.env_id, self.service, f"{self.run_dir}/{F.DROP_DIR}",
                                staged["stage_id"], request_id=uuid.uuid4().hex)
            self.counts["downlink_ops"] += 1
            ack = await asyncio.wait_for(future, self.ack_timeout)
            return bool(ack.get("ok"))
        except asyncio.TimeoutError:
            self.fault("ack_timeout", rid=rid)
            return False
        except Exception as error:  # noqa: BLE001
            self.fault("drop_failed", rid=rid, error=f"{type(error).__name__}: {error}"[:300])
            return False
        finally:
            self._acks.pop(str(rid), None)

    # Restart and close.

    def _abort_calls(self, why: str) -> None:
        for call in list(self._calls.values()):
            if call.task is not None:
                call.task.cancel()
        self._calls.clear()
        for future in self._acks.values():
            if not future.done():
                future.set_result({"ok": False, "why": why})

    async def restart(self, reader: _Reader | None = None) -> None:
        """Kill what is left of relayd and start a new one on the same port.

        With ``reader`` (the relayd exec that a fault was seen on), nothing
        happens when that exec was already replaced: one fault seen twice
        (a restart spawned from a frame while the pump sees the same exec
        end) must not cost the new relayd its life."""
        async with self._restart_lock:
            if self.closed:
                return
            if reader is not None and reader is not self._run:
                return
            if self.counts["restarts"] >= self.max_restarts:
                self.fault("restart_cap", restarts=self.counts["restarts"])
                self.closed = True
                return
            for old in (self._run, self._tail):
                if old is not None:
                    old.retired = True
            since = time.monotonic() - self._last_restart
            self._restart_delay = min(30.0, max(1.0, self._restart_delay * 2)) if since < 10 else 0.0
            if self._restart_delay:
                await asyncio.sleep(self._restart_delay)
                if self.closed:
                    return
            self.counts["restarts"] += 1
            self._last_restart = time.monotonic()
            await self._kill(self._tail)
            await self._kill(self._run)
            self._abort_calls("restart")
            exec_id = await self._start_relayd()
            self._reset(exec_id)
            if self.closed:  # close() ran meanwhile: the new relayd must not outlive it
                await self._kill(self._run)

    async def close(self) -> dict:
        """Stop serving: kill relayd and its tail, drop in flight calls."""
        self.closed = True
        await self._kill(self._tail)
        await self._kill(self._run)
        self._abort_calls("closed")
        for task in list(self._tasks):
            task.cancel()
        return self.stats()

    # Test hooks.

    def inject_gap(self, frames: int = 1) -> None:
        """Drop the next ``frames`` REQ frame lines as an E2B stream reattach
        would; the gap must then be recovered by RESEND (scenario C)."""
        self._gap_hook += frames


async def read_response(reader: asyncio.StreamReader, method: str) -> tuple:
    """``(status line, raw header lines, body)`` of one HTTP/1.x response."""
    while True:
        status = (await reader.readuntil(b"\r\n"))[:-2].decode("latin-1")
        lines: list = []
        size = 0
        while True:
            line = await reader.readuntil(b"\r\n")
            if line == b"\r\n":
                break
            size += len(line)
            if size > F.MAX_HEADER_BYTES or len(lines) >= F.MAX_HEADER_LINES:
                raise RelayError("response head too large")
            lines.append(line[:-2].decode("latin-1"))
        code = F.status_code(status)
        if 100 <= code < 200 and code != 101:
            continue
        break
    names = [F.header_name(line) for line in lines]
    if method == "HEAD" or code < 200 or code in (204, 304):
        return status, lines, b""
    codings = [line.split(":", 1)[1].strip().lower() for line, name in zip(lines, names)
               if name == "transfer-encoding"]
    if codings and codings[-1] == "chunked":
        body = bytearray()
        while True:
            size_line = (await reader.readuntil(b"\r\n"))[:-2].split(b";", 1)[0].strip()
            chunk = int(size_line, 16)
            if chunk == 0:
                while (await reader.readuntil(b"\r\n")) != b"\r\n":
                    pass
                break
            if len(body) + chunk > F.MAX_BODY:
                raise RelayError("response body too large")
            body += await reader.readexactly(chunk)
            await reader.readexactly(2)
        return status, lines, bytes(body)
    lengths = [line.split(":", 1)[1].strip() for line, name in zip(lines, names) if name == "content-length"]
    if lengths:
        if len(set(lengths)) != 1 or not lengths[0].isdigit() or int(lengths[0]) > F.MAX_BODY:
            raise RelayError("bad response content length")
        return status, lines, await reader.readexactly(int(lengths[0]))
    body = await reader.read(F.MAX_BODY + 1)
    rest = body
    while rest:
        rest = await reader.read(F.MAX_BODY + 1 - len(body))
        body += rest
        if len(body) > F.MAX_BODY:
            raise RelayError("response body too large")
    return status, lines, body
