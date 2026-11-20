"""WP3 relay tests: d153r/2 (DESIGN_v3 5.5, 4.6; T3 of 5.7; scenario C of 12.1).

Run from the task root: ``python -m pytest setup/tests/test_relay.py``.

Offline, standard library plus pytest: the codec, relayd itself under
``python3.11 -I -S`` (``D153_PY311``, else ``python3.11`` on PATH, else
this interpreter) and the Judge side ``RelayChannel`` over a local stand in
of the broker's exec and copy calls (``LocalBroker``: execs are local
processes). T3 runs offline against a scripted endpoint that answers with
the recorded client responses.

Opt in:

* ``D153_RELAY_PROXY_KWARGS``: a JSON file with the ``start_adapter_proxy``
  arguments of the OpenHands recording (its sha256 must equal
  ``proxy_arguments_sha256.openhands`` of ``setup/m1/fixtures/manifest.json``).
  With ``nemo_evaluator`` importable, T3 then runs through the real NeMo
  Evaluator proxy with a scripted model answering the recorded upstream
  responses, directly and through relayd.
* ``D153_RELAY_RIG=1`` with a broker endpoint (``RSI_SANDBOX_SOCKET``,
  ``RSI_SANDBOX_TOKEN``, ``RSI_SANDBOX_PYTHONPATH``, as the M1 rig's
  ``endpoint.env`` gives them): the same checks with relayd in an E2B
  sandbox of the rig's SWE-bench Verified image, network ``none``, through
  the real broker; ``D153_RELAY_REPORT`` names a JSON report file. With
  ``D153_RELAY_OPENAI_TARGET`` (an ``openai==2.46.0`` install for Python
  3.11 made with ``uv pip install --target``, the client stack LiteLLM uses
  under OpenHands), a live client also runs in the sandbox through relayd.
* ``D153_M1_FORBID``: comma separated site strings that must not occur in
  the relay files.
"""

from __future__ import annotations

import ast
import asyncio
import base64
import hashlib
import io
import json
import lzma
import os
import random
import re
import shutil
import signal
import socket
import subprocess
import sys
import tarfile
import threading
import time
import uuid
from collections import Counter
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
TOOLS = ROOT / "environment" / "tools"
RELAY_DIR = TOOLS / "d153nel" / "relay"
JUDGE_COPY = ROOT / "tests" / "d153nel" / "relay"
FIXTURES = ROOT / "setup" / "m1" / "fixtures"
PINS = json.loads((ROOT / "setup" / "m1" / "pins.json").read_text())
sys.path.insert(0, str(TOOLS))

from d153nel.relay import channel as C  # noqa: E402
from d153nel.relay import frames as F  # noqa: E402
from d153nel.relay import relayd as R  # noqa: E402
from d153nel.relay import replay as P  # noqa: E402

RELAY_FILES = ("__init__.py", "channel.py", "frames.py", "relayd.py", "replay.py")
OWN = "9a8fb3a06bc44469"  # the session of the OpenHands recording


def python311() -> str:
    for candidate in (os.environ.get("D153_PY311"), shutil.which("python3.11"),
                      str(Path.home() / ".local" / "bin" / "python3.11")):
        if candidate and Path(candidate).exists():
            return candidate
    return sys.executable


PY311 = python311()


def read_xz_jsonl(path: Path) -> list:
    return [json.loads(line) for line in lzma.decompress(path.read_bytes()).decode().splitlines() if line]


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


# Local stand in of the broker's exec and copy calls.


class _LocalExec:
    def __init__(self, broker: "LocalBroker", exec_id: str, argv, env, merge_stderr, timeout_sec) -> None:
        self.broker = broker
        self.exec_id = exec_id
        self.out = bytearray()
        self.err = bytearray()
        self.raw_out = 0
        self.state = "running"
        self.exit_code = None
        self.killed = False
        full_env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), **(env or {})}
        self.proc = subprocess.Popen(argv, stdout=subprocess.PIPE,
                                     stderr=subprocess.STDOUT if merge_stderr else subprocess.PIPE,
                                     env=full_env, start_new_session=True)
        self.threads = [threading.Thread(target=self._pump, args=(self.proc.stdout, True), daemon=True)]
        if not merge_stderr:
            self.threads.append(threading.Thread(target=self._pump, args=(self.proc.stderr, False), daemon=True))
        for thread in self.threads:
            thread.start()
        threading.Thread(target=self._reap, args=(timeout_sec,), daemon=True).start()

    def _pump(self, stream, is_out: bool) -> None:
        for chunk in iter(lambda: os.read(stream.fileno(), 65536), b""):
            with self.broker.cond:
                if is_out:
                    chunk = self.broker._lose(self.exec_id, self.raw_out, chunk)
                    self.raw_out += len(chunk) if chunk is not None else 0
                    self.out += chunk or b""
                else:
                    self.err += chunk
                self.broker.cond.notify_all()

    def _reap(self, timeout_sec) -> None:
        try:
            code = self.proc.wait(timeout=timeout_sec)
            timed_out = False
        except subprocess.TimeoutExpired:
            self.kill(signal.SIGKILL)
            code = self.proc.wait()
            timed_out = True
        for thread in self.threads:
            thread.join(timeout=5)
        with self.broker.cond:
            self.exit_code = code if code >= 0 else 128 - code
            self.state = "timed_out" if timed_out else ("killed" if self.killed else "exited")
            self.broker.cond.notify_all()

    def kill(self, sig) -> None:
        self.killed = True
        try:
            os.killpg(self.proc.pid, sig)
        except ProcessLookupError:
            pass


class LocalBroker:
    """The v2 client calls the relay uses (``exec_start``, ``exec_wait``,
    ``exec_kill``, ``upload_stage``, ``copy_in``), run on this machine, with
    byte loss injection on an exec's stdout (an E2B stream reattach)."""

    def __init__(self) -> None:
        self.cond = threading.Condition()
        self.execs: dict = {}
        self.stages: dict = {}
        self.ops: Counter = Counter()
        self.losses: dict = {}
        self.argv_log: list = []

    def lose(self, exec_id: str, after: int, length: int) -> None:
        """Drop ``length`` bytes of stdout starting at stream byte ``after``."""
        self.losses.setdefault(exec_id, []).append([after, length])

    def _lose(self, exec_id: str, position: int, chunk: bytes):
        for loss in self.losses.get(exec_id, ()):
            start, length = loss
            if length <= 0 or position + len(chunk) <= start:
                continue
            cut_from = max(0, start - position)
            cut_to = min(len(chunk), cut_from + length)
            loss[1] -= cut_to - cut_from
            chunk = chunk[:cut_from] + chunk[cut_to:]
        return chunk

    def exec_start(self, env_id, service, argv, *, cwd=None, env=None, user=None, timeout_sec=None,
                   merge_stderr=False, request_id=None):
        size = sum(len(a.encode()) for a in argv) + sum(len(k) + len(v.encode()) for k, v in (env or {}).items())
        if size > F.COMMAND_CAP:
            raise RuntimeError("argv plus env over the 64 KiB cap")
        self.ops["exec_start"] += 1
        exec_id = uuid.uuid4().hex
        self.argv_log.append(list(argv))
        self.execs[exec_id] = _LocalExec(self, exec_id, argv, env, merge_stderr, timeout_sec)
        return exec_id

    def exec_wait(self, exec_id, stdout_offset=0, stderr_offset=0, wait_sec=25, max_bytes=1024 * 1024):
        record = self.execs[exec_id]
        end = time.monotonic() + wait_sec
        with self.cond:
            while (record.state == "running" and len(record.out) <= stdout_offset
                   and len(record.err) <= stderr_offset and time.monotonic() < end):
                self.cond.wait(max(0.0, end - time.monotonic()))
            out = bytes(record.out[stdout_offset:stdout_offset + max_bytes])
            err = bytes(record.err[stderr_offset:stderr_offset + max_bytes - len(out)])
            return {"state": record.state, "exit_code": record.exit_code,
                    "stdout_b64": base64.b64encode(out).decode(), "stderr_b64": base64.b64encode(err).decode(),
                    "stdout_offset": stdout_offset + len(out), "stderr_offset": stderr_offset + len(err),
                    "stdout_total": len(record.out), "stderr_total": len(record.err), "truncated": False}

    def exec_kill(self, exec_id, signal_name="TERM", scope="group"):
        self.ops["exec_kill"] += 1
        self.execs[exec_id].kill(signal.SIGKILL if signal_name == "KILL" else signal.SIGTERM)
        return {"ok": True}

    def upload_stage(self, data):
        self.ops["stage_put"] += 1
        stage_id = uuid.uuid4().hex
        self.stages[stage_id] = bytes(data)
        return {"stage_id": stage_id}

    def copy_in(self, env_id, service, dest_dir, stage_id, request_id=None):
        self.ops["copy_in"] += 1
        data = self.stages.pop(stage_id)
        Path(dest_dir).mkdir(parents=True, exist_ok=True)
        with tarfile.open(fileobj=io.BytesIO(data)) as archive:
            archive.extractall(dest_dir, filter="data") if sys.version_info >= (3, 12) else archive.extractall(dest_dir)
        return {"entries": 1}

    def close(self) -> None:
        for record in self.execs.values():
            if record.state == "running":
                record.kill(signal.SIGKILL)


# A scripted HTTP endpoint (stands in for the proxy or for the model).


class ScriptServer:
    """Answers each request with ``handler(index, request)``, which returns
    ``(status line, header lines, body)``, ``("delay", seconds, answer)`` or
    None (close without an answer). Records every request as raw bytes."""

    def __init__(self, handler) -> None:
        self.handler = handler
        self.requests: list = []
        self.disconnects = 0
        self.lock = threading.Lock()
        self.sock = socket.socket()
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(64)
        self.port = self.sock.getsockname()[1]
        self.stopped = False
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        while not self.stopped:
            try:
                sock, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(sock,), daemon=True).start()

    def _serve(self, sock) -> None:
        conn = R.Connection(sock, timeout=30)
        try:
            while True:
                try:
                    req = conn.read_request(30.0, lambda r: None)
                except (R.BadRequest, OSError):
                    return
                if req is None:
                    return
                raw = (f"{req.method} {req.target} {req.version}\r\n" + "".join(h + "\r\n" for h in req.headers)
                       + "\r\n").encode("latin-1") + req.body
                with self.lock:
                    index = len(self.requests)
                    self.requests.append(raw)
                answer = self.handler(index, req)
                if answer is not None and answer[0] == "delay":
                    deadline = time.monotonic() + answer[1]
                    while time.monotonic() < deadline:
                        if R.Relayd._client_gone(sock):
                            with self.lock:
                                self.disconnects += 1
                            return
                        time.sleep(0.05)
                    answer = answer[2]
                if answer is None:
                    return
                status_line, lines, body = answer
                sock.sendall((status_line + "\r\n" + "".join(h + "\r\n" for h in lines) + "\r\n").encode("latin-1")
                             + body)
                if any(F.header_name(h) == "connection" and "close" in h.lower() for h in lines):
                    return
        finally:
            sock.close()

    def stop(self) -> None:
        self.stopped = True
        self.sock.close()


def json_answer(body: bytes, status: int = 200) -> tuple:
    return (R._status_line(status), ["date: Sun, 04 Oct 2026 12:00:00 GMT", "server: uvicorn",
                                     f"content-length: {len(body)}", "content-type: application/json"], body)


def echo_handler(index, req):
    body = json.dumps({"index": index, "sha256": F.sha256(req.body), "n": len(req.body)}).encode()
    return json_answer(body)


# Relay sessions on this machine.


class LocalRelay:
    """relayd as a local process behind ``LocalBroker`` plus a channel."""

    def __init__(self, tmp: Path, proxy_port: int, *, sid: str = OWN, **options) -> None:
        self.root = tmp / "sb"
        self.broker = LocalBroker()
        self.relay_port = free_port()
        self.sid = sid
        self.proxy_port = proxy_port
        self.options = dict(python=PY311, relayd=str(self.root / "opt/d153/relayd.py"),
                            run_dir=str(self.root / "opt/d153/run"), port=self.relay_port,
                            heartbeat=0.5, poll_sec=2.0, **options)
        self.channel = None
        self.task = None

    async def __aenter__(self):
        self.channel = await C.RelayChannel.launch(self.broker, "local-env", f"http://127.0.0.1:{self.proxy_port}",
                                                   self.sid, **self.options)
        self.task = asyncio.get_running_loop().create_task(self.channel.run())
        await self.channel.wait_ready(30)
        return self

    async def __aexit__(self, *exc):
        await self.channel.close()
        await asyncio.wait_for(self.task, 30)
        self.broker.close()

    async def replay(self, records, **options) -> list:
        return await asyncio.to_thread(P.replay, "127.0.0.1", self.relay_port, records, **options)


def run(coro):
    return asyncio.run(coro)


async def settled_stats(channel, ready, timeout: float = 30.0) -> dict:
    """``channel.stats()`` once ``ready(stats)`` holds, or after ``timeout``.
    relayd reports a request it answers itself (the local routes and the
    refusals) in a STAT frame on its output, written before the answer;
    the channel reads that output on its own schedule, so the client can
    hold the answer before the count moves. ``channel.idle()`` covers only
    forwarded calls."""
    end = time.monotonic() + timeout
    while True:
        stats = channel.stats()
        if ready(stats) or time.monotonic() > end:
            return stats
        await asyncio.sleep(0.05)


async def new_instance(channel, old_pid: int, timeout: float) -> dict:
    """Wait for the HELLO of a relayd other than ``old_pid``."""
    end = time.monotonic() + timeout
    while not (channel.ready.is_set() and channel.hello and channel.hello.get("pid") != old_pid):
        if time.monotonic() > end:
            raise TimeoutError("no new relayd instance")
        await asyncio.sleep(0.05)
    return channel.hello


def raw_post(target: str, body: bytes, extra=(), sid_host: str = "127.0.0.1:4000") -> dict:
    head = (f"POST {target} HTTP/1.1\r\nHost: {sid_host}\r\nContent-Type: application/json\r\n"
            + "".join(f"{h}\r\n" for h in extra) + f"Content-Length: {len(body)}\r\n\r\n")
    return {"raw_b64": base64.b64encode(head.encode() + body).decode()}


# Packaging and the standard library rule.


def test_byte_copies_equal():
    """tests/d153nel/relay is a byte copy of environment/tools/d153nel/relay."""
    originals = sorted(p.name for p in RELAY_DIR.glob("*.py"))
    copies = sorted(p.name for p in JUDGE_COPY.glob("*.py"))
    assert originals == sorted(RELAY_FILES)
    assert copies == originals
    for name in originals:
        assert (RELAY_DIR / name).read_bytes() == (JUDGE_COPY / name).read_bytes(), name


def test_in_sandbox_files_import_only_the_standard_library():
    stdlib = set(sys.stdlib_module_names)
    for name in ("relayd.py", "frames.py", "replay.py"):
        tree = ast.parse((RELAY_DIR / name).read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                roots = [alias.name.split(".")[0] for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                if node.level:  # ``from . import frames`` (package mode only)
                    assert node.module is None and [a.name for a in node.names] == ["frames"], name
                    continue
                roots = [node.module.split(".")[0]]
            else:
                continue
            for root in roots:
                assert root in stdlib or root == "__future__", (name, root)


def test_selftest_under_isolated_no_site_python(tmp_path):
    """relayd plus frames alone in a directory, ``python3.11 -I -S``: no
    module outside the standard library is loaded, site is off."""
    for name in ("relayd.py", "frames.py"):
        shutil.copy2(RELAY_DIR / name, tmp_path / name)
    out = subprocess.run([PY311, "-I", "-S", str(tmp_path / "relayd.py"), "selftest"], capture_output=True,
                         text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    report = json.loads(out.stdout)
    assert report["non_stdlib_modules"] == [] and report["site_loaded"] is False
    assert report["flags"] == {"isolated": 1, "no_site": 1}
    if Path(PY311).name.startswith("python3.11"):
        assert report["python"].startswith("3.11.")


def test_wording_of_the_relay_files():
    """No em or en dash characters in the WP3 files; no site string from
    ``D153_M1_FORBID`` (cluster, host, account or key path names)."""
    forbid = [w.strip().lower() for w in os.environ.get("D153_M1_FORBID", "").split(",") if w.strip()]
    paths = [RELAY_DIR / name for name in RELAY_FILES] + [Path(__file__)]
    for path in paths:
        text = path.read_text()
        assert "\u2014" not in text and "\u2013" not in text, path
        for word in forbid:
            assert word not in text.lower(), (path, "site string")


# Codec.


def test_frame_roundtrip_and_rejections():
    payload = F.dumps({"ev": "hb", "x": "y" * 1000})
    line = F.encode_line(7, "STAT", "-", payload)
    frame = F.decode_line(line)
    assert (frame.seq, frame.type, frame.id, frame.payload) == (7, "STAT", "-", payload)
    head, blob = line.rsplit(b" ", 1)
    bad = [
        b"R1" + line[2:],                                   # old protocol
        line.replace(b" STAT ", b" WHAT "),                 # unknown type
        line.replace(b"R2 7 ", b"R2 07 "),                  # seq with a leading zero
        head + b" " + blob[:-6] + b"\n",                    # truncated base64 or zlib
        head[:-16] + b"0" * 16 + b" " + blob,               # payload hash mismatch
        b"R2 8 STAT - " + b"0" * 16 + b" " + base64.b64encode(b"not zlib") + b"\n",
        line.replace(b" - ", b" ../x "),                    # bad id
    ]
    for item in bad:
        with pytest.raises(F.FrameError):
            F.decode_line(item)
    bomb = base64.b64encode(__import__("zlib").compress(b"\0" * (F.PART_RAW + F.MAX_HEAD_JSON + 10)))
    with pytest.raises(F.FrameError):
        F.decode_line(b"R2 9 STAT - " + b"0" * 16 + b" " + bomb + b"\n")


def test_line_splitter_resynchronizes_after_lost_bytes():
    lines = [F.encode_line(i, "STAT", "-", F.dumps({"i": i})) for i in range(1, 6)]
    stream = b"".join(lines)
    cut = len(lines[0]) + 10
    damaged = stream[:cut] + stream[cut + len(lines[1]):]  # the tail of 2 and the head of 3 are lost
    splitter = F.LineSplitter()
    got = []
    for i in range(0, len(damaged), 7):
        got += splitter.feed(damaged[i:i + 7])
    decoded = []
    for line in got:
        try:
            decoded.append(F.decode_line(line).seq)
        except F.FrameError:
            decoded.append("bad")
    assert decoded == [1, "bad", 4, 5]
    small = F.LineSplitter(max_line=64)
    assert small.feed(b"x" * 100) == [] and small.feed(b"yyy\nok\n") == [b"ok\n"]


def test_delta_rebuild_with_sha_on_the_recorded_openhands_bodies():
    """Every recorded OpenHands request body, delta encoded as relayd does
    and rebuilt as the Judge does: byte equal, and the uplink is small."""
    records = read_xz_jsonl(FIXTURES / "openhands" / "client.jsonl.xz")
    sender, receiver = [], {}
    raw_total = encoded_total = 0
    from collections import deque

    sender = deque(maxlen=F.HISTORY)
    receiver_hist = deque(maxlen=F.HISTORY)
    for rid, record in enumerate(records, 1):
        body = base64.b64decode(record["body_b64"])
        headers = [f"{k}: {v}" for k, v in record["headers"]]
        payload = F.req_payload("POST", record["path"], "HTTP/1.1", headers, body, sender)
        sender.append((rid, body))
        lines = [F.encode_line(rid, "REQ", fid, part) for fid, part in F.split_parts(rid, payload)]
        encoded_total += sum(len(line) for line in lines)
        raw_total += len(body)
        rebuilt = F.decode_req(rid, b"".join(F.decode_line(line).payload for line in lines), dict(receiver_hist))
        receiver_hist.append((rid, rebuilt.body))
        assert rebuilt.body == body and rebuilt.headers == headers and rebuilt.target == record["path"]
    assert len(records) == 215 and raw_total > 20_000_000
    # About 0.4 percent of the raw bytes: the whole session fits one stdout stream many times over.
    assert encoded_total < raw_total / 50, (encoded_total, raw_total)
    assert encoded_total < F.ROTATE_AT


def test_delta_sha_mismatch_and_unknown_base_are_refused():
    base = os.urandom(5000)
    body = base[:3000] + b"new" + base[3000:]
    payload = F.req_payload("POST", f"/s/{OWN}/chat/completions", "HTTP/1.1", [], body, [(1, base)])
    head, _, middle = payload.partition(b"\n")
    assert json.loads(head)["base"] == 1 and middle == b"new"
    assert F.decode_req(2, payload, {1: base}).body == body
    with pytest.raises(F.FrameError):
        F.decode_req(2, payload, {1: base[:-1] + b"x"})  # rebuilt body fails the sha256
    with pytest.raises(F.FrameError):
        F.decode_req(2, payload, {})  # base unknown
    with pytest.raises(F.FrameError):
        F.decode_req(2, head + b"\nnex", {1: base})  # changed middle


def test_large_request_is_split_into_parts_and_rebuilt():
    body = os.urandom(3 * F.PART_RAW + 12345)
    payload = F.req_payload("POST", f"/s/{OWN}/chat/completions", "HTTP/1.1", ["a: b"], body, [])
    parts = F.split_parts(41, payload)
    assert [fid for fid, _ in parts] == [f"41:{i}:4" for i in range(4)]
    for fid, part in parts:
        assert F.parse_part_id(fid)[0] == 41
        assert len(F.encode_line(1, "REQ", fid, part)) < F.MAX_LINE
    assert F.decode_req(41, b"".join(part for _, part in parts), {}).body == body


def test_path_pinning_and_local_routes():
    own = f"/s/{OWN}"
    assert R.local_route("POST", own + "/chat/completions", OWN) == ("forward",)
    assert R.local_route("POST", own, OWN) == ("forward",)
    assert R.local_route("POST", own + "/chat/completions?x=1", OWN) == ("forward",)
    for target in ("/s/0123456789abcdef/chat/completions", "/chat/completions", "/v1/chat/completions",
                   own + "x/chat/completions", own + "%2Fchat/completions", "/s/%39a8f/chat",
                   "http://127.0.0.1:4000" + own + "/chat/completions", "/health", own + "/chat completions"):
        assert R.local_route("POST", target, OWN)[0] == 404, target
    assert R.local_route("GET", "/health", OWN) == (200, R.HEALTH_BODY)
    assert R.local_route("GET", "/health?probe=1", OWN) == (200, R.HEALTH_BODY)
    assert R.local_route("GET", "/%68ealth", OWN) == (200, R.HEALTH_BODY)  # decoded as uvicorn does
    for method, target in (("GET", own + "/health"), ("GET", "/v1/models"), ("GET", own + "/models"),
                           ("HEAD", "/health"), ("PUT", own + "/chat/completions"), ("DELETE", own),
                           ("OPTIONS", "*"), ("PATCH", own + "/chat/completions")):
        assert R.local_route(method, target, OWN) == (405, R.NOT_ALLOWED_BODY), (method, target)
    # The Judge applies the same rule to every REQ frame.
    assert F.forward_session("POST", own + "/chat/completions") == OWN
    assert F.forward_session("GET", own + "/chat/completions") is None
    assert F.forward_session("POST", "/s/abc/chat") == "abc"


def test_header_framing_keeps_bytes_and_fixes_length():
    lines = ["date: x", "server: uvicorn", "content-type: application/json", "content-length: 990"]
    assert F.framed_headers(lines, "HTTP/1.1 200 OK", 990) == lines
    assert F.framed_headers(lines, "HTTP/1.1 200 OK", 5)[-1] == "content-length: 5"
    chunked = ["Host: h", "Transfer-Encoding: chunked", "X: y"]
    assert F.set_content_length(chunked, 12) == ["Host: h", "Content-Length: 12", "X: y"]
    assert F.framed_headers(["date: x"], "HTTP/1.1 204 No Content", 0) == ["date: x"]
    assert F.request_bytes("POST", "/s/a", "HTTP/1.1", ["Host: h", "Content-Length:  3 "], b"abc") == \
        b"POST /s/a HTTP/1.1\r\nHost: h\r\nContent-Length:  3 \r\n\r\nabc"


def test_downlink_messages_are_checked():
    blob = F.response_msg(3, "HTTP/1.1 200 OK", ["a: b"], b"xyz")
    header, body = F.decode_msg(blob)
    assert header["id"] == 3 and body == b"xyz"
    import zlib

    raw = zlib.decompress(blob)
    with pytest.raises(F.FrameError):
        F.decode_msg(zlib.compress(raw[:-1] + b"q"))
    with pytest.raises(F.FrameError):
        F.decode_msg(F.encode_msg({"kind": "resp", "id": 1, "status_line": "HTTP/1.1 200 OK\r\nX: y",
                                   "headers": []}))
    with pytest.raises(F.FrameError):
        F.decode_msg(F.encode_msg({"kind": "shell", "id": 1}))
    assert F.decode_msg(F.resend_msg(17))[0]["from"] == 17


# relayd and the channel on this machine.


PROBES = [
    ("GET", "/health"), ("GET", "/health?x=1"), ("GET", f"/s/{OWN}/health"), ("GET", "/v1/models"),
    ("GET", f"/s/{OWN}/models"), ("HEAD", "/health"), ("PUT", f"/s/{OWN}/chat/completions"),
    ("DELETE", f"/s/{OWN}"), ("OPTIONS", "/health"), ("PATCH", f"/s/{OWN}/chat/completions"),
]


def probe_records(close_last: bool = True) -> list:
    records = []
    for method, target in PROBES:
        records.append({"raw_b64": base64.b64encode(
            f"{method} {target} HTTP/1.1\r\nHost: 127.0.0.1:4000\r\nAccept: */*\r\n\r\n".encode()).decode()})
    if close_last:
        records.append({"raw_b64": base64.b64encode(
            b"GET /health HTTP/1.1\r\nHost: 127.0.0.1:4000\r\nConnection: close\r\n\r\n").decode()})
    return records


def normalize_date(raw: bytes) -> bytes:
    """The answering server's own Date header value is wall clock time."""
    return re.sub(rb"(?m)^date: [^\r]*\r$", b"date: <now>\r", raw, count=1)


def test_status_codes_mirror_the_proxy_routes(tmp_path):
    """relayd answers the proxy's non POST routes itself (200, 405) with the
    proxy's bodies and uvicorn's header layout; POSTs outside the own
    session get 404 (D19)."""
    async def main():
        upstream = ScriptServer(echo_handler)
        async with LocalRelay(tmp_path, upstream.port) as relay:
            results = await relay.replay(probe_records())
            refused = await relay.replay([raw_post("/s/0123abcd/chat/completions", b"{}"),
                                          raw_post("/chat/completions", b"{}")])
            await relay.channel.idle()
            answered_locally = len(probe_records()) + 2  # the probes plus the two refusals
            stats = await settled_stats(relay.channel, lambda s: s["local"] + s["refused"] >= answered_locally)
        upstream.stop()
        return results, refused, stats, upstream

    results, refused, stats, upstream = run(main())
    statuses = [r["status"] for r in results]
    assert statuses == [200, 200, 405, 405, 405, 405, 405, 405, 405, 405, 200]
    head = base64.b64decode(results[0]["raw_b64"])
    assert normalize_date(head) == (b"HTTP/1.1 200 OK\r\ndate: <now>\r\nserver: uvicorn\r\ncontent-length: 15\r\n"
                                    b"content-type: application/json\r\n\r\n{\"status\":\"ok\"}")
    assert base64.b64decode(results[5]["raw_b64"]).endswith(b"\r\n\r\n")  # HEAD: no body
    assert base64.b64decode(results[-1]["raw_b64"]).split(b"\r\n\r\n")[0].endswith(b"connection: close")
    assert [r["status"] for r in refused] == [404, 404]
    assert upstream.requests == []  # nothing was forwarded
    assert stats["local"] == 11 and stats["refused"] == 2 and stats["calls"] == 0
    assert "GET /health 200" in stats["census"] and "POST /s/<other>/chat/completions 404" in stats["census"]


def test_options_a_and_b_cancel_abort_chunked_and_continue(tmp_path):
    big = json.dumps({"content": base64.b64encode(os.urandom(150_000)).decode()}).encode()
    gone = []

    def handler(index, req):
        kind = req.headers and next((h.split(":", 1)[1].strip() for h in req.headers
                                     if F.header_name(h) == "x-case"), "")
        if kind == "big":
            return json_answer(big)
        if kind == "slow":
            return ("delay", 3.0, json_answer(b'{"late":true}'))
        if kind == "drop":
            gone.append(index)
            return None
        return echo_handler(index, req)

    target = f"/s/{OWN}/chat/completions"

    async def main():
        upstream = ScriptServer(handler)
        async with LocalRelay(tmp_path, upstream.port) as relay:
            small = await relay.replay([raw_post(target, b'{"a":%d}' % i) for i in range(3)])
            large = await relay.replay([raw_post(target, b'{"big":1}', ["X-Case: big"])])
            cancel = await relay.replay([raw_post(target, b'{"slow":1}', ["X-Case: slow"])], close_after_send=0)
            await asyncio.sleep(4.0)
            aborted = await relay.replay([raw_post(target, b'{"drop":1}', ["X-Case: drop"])])
            chunked = {"raw_b64": base64.b64encode(
                f"POST {target} HTTP/1.1\r\nHost: h\r\nTransfer-Encoding: chunked\r\nExpect: 100-continue\r\n\r\n"
                "5\r\nhello\r\n6\r\n world\r\n0\r\n\r\n".encode()).decode()}
            chunk = await relay.replay([chunked])
            await relay.channel.idle()
            stats = relay.channel.stats()
            ops = dict(relay.broker.ops)
        upstream.stop()
        return small, large, cancel, aborted, chunk, stats, ops, upstream

    small, large, cancel, aborted, chunk, stats, ops, upstream = run(main())
    for i, result in enumerate(small):
        body = base64.b64decode(result["raw_b64"]).split(b"\r\n\r\n", 1)[1]
        assert json.loads(body)["sha256"] == F.sha256(b'{"a":%d}' % i)
    raw_big = base64.b64decode(large[0]["raw_b64"])
    assert raw_big.split(b"\r\n\r\n", 1)[1] == big and f"content-length: {len(big)}".encode() in raw_big
    assert cancel[0].get("closed_after_send") and upstream.disconnects == 1
    assert "error" in aborted[0]  # the client sees a closed connection, as with a failed proxy connection
    raw_chunk = base64.b64decode(chunk[0]["raw_b64"])
    assert raw_chunk.startswith(b"HTTP/1.1 100 Continue\r\n\r\nHTTP/1.1 200 OK")
    assert json.loads(raw_chunk.split(b"\r\n\r\n")[2])["sha256"] == F.sha256(b"hello world")
    forwarded = upstream.requests[-1].decode("latin-1")
    assert "Content-Length: 11\r\n" in forwarded and "Transfer-Encoding" not in forwarded
    assert stats["option_b"] == 1 and stats["option_a"] == 4 and stats["calls"] == 5
    assert stats["cancels"] == 1 and stats["aborts"] == 1 and stats["faults"] >= 1
    assert stats["transit_p50"] is not None and stats["transit_p95"] >= stats["transit_p50"]
    assert ops["copy_in"] >= 2 and ops["stage_put"] >= 2  # install plus option B


def test_resend_recovers_an_injected_gap_and_lost_bytes(tmp_path):
    """Two kinds of uplink loss: a whole REQ frame dropped on the Judge side
    (the scenario C hook) and bytes cut out of relayd's stdout in the middle
    of frames, as an E2B stream reattach loses them."""
    target = f"/s/{OWN}/chat/completions"

    async def main():
        upstream = ScriptServer(echo_handler)
        async with LocalRelay(tmp_path, upstream.port) as relay:
            first = await relay.replay([raw_post(target, b'{"n":0}')])
            relay.channel.inject_gap(1)
            gap = await relay.replay([raw_post(target, b'{"n":1}'), raw_post(target, b'{"n":2}')])
            out = relay.broker.execs[relay.channel.exec_id].raw_out
            relay.broker.lose(relay.channel.exec_id, out + 30, 200)
            lost = await relay.replay([raw_post(target, b'{"n":3}' + b" " * 3000)])
            await relay.channel.idle()
            stats = relay.channel.stats()
        upstream.stop()
        return first, gap, lost, stats, upstream

    first, gap, lost, stats, upstream = run(main())
    for result in first + gap + lost:
        assert result.get("status") == 200, result
    assert stats["gaps"] >= 2 and stats["resends"] >= 2 and stats["restarts"] == 0
    assert stats["bad_lines"] >= 1
    assert len(upstream.requests) == 4  # each call forwarded exactly once


def test_spill_rotation_and_tail_rotation(tmp_path):
    """relayd switches to the spill file at ``--rotate-at``; tails stop at
    their byte limit and the next one continues; nothing is lost."""
    target = f"/s/{OWN}/chat/completions"
    bodies = [json.dumps({"i": i, "x": base64.b64encode(os.urandom(3000)).decode()}).encode() for i in range(40)]

    async def main():
        upstream = ScriptServer(echo_handler)
        async with LocalRelay(tmp_path, upstream.port, rotate_at=20_000, tail_limit=16_000) as relay:
            results = await relay.replay([raw_post(target, body) for body in bodies])
            await relay.channel.idle()
            stats = relay.channel.stats()
        upstream.stop()
        return results, stats

    results, stats = run(main())
    for body, result in zip(bodies, results):
        answer = json.loads(base64.b64decode(result["raw_b64"]).split(b"\r\n\r\n", 1)[1])
        assert answer["sha256"] == F.sha256(body)
    assert stats["spills"] == 1 and stats["tails"] >= 3 and stats["calls"] == 40 and stats["faults"] == 0


def test_restart_after_kill(tmp_path):
    """The agent is root and can kill relayd: the channel starts a new one on
    the same port, the call in flight is lost, the client's retry works."""
    target = f"/s/{OWN}/chat/completions"

    def handler(index, req):
        if index == 1:
            return ("delay", 2.0, json_answer(b'{"late":true}'))
        return echo_handler(index, req)

    async def main():
        upstream = ScriptServer(handler)
        async with LocalRelay(tmp_path, upstream.port) as relay:
            before = await relay.replay([raw_post(target, b'{"n":0}')])
            pid = relay.channel.hello["pid"]
            pending = asyncio.ensure_future(relay.replay([raw_post(target, b'{"n":1}')]))
            await asyncio.sleep(0.8)
            os.kill(pid, signal.SIGKILL)
            lost = await pending
            await new_instance(relay.channel, pid, 30)
            after = await relay.replay([raw_post(target, b'{"n":2}')])
            await relay.channel.idle()
            stats = relay.channel.stats()
            new_pid = relay.channel.hello["pid"]
        upstream.stop()
        return before, lost, after, stats, pid, new_pid

    before, lost, after, stats, pid, new_pid = run(main())
    assert before[0]["status"] == 200 and after[0]["status"] == 200
    assert "error" in lost[0]
    assert stats["restarts"] == 1 and new_pid != pid


def test_a_restart_asked_for_by_a_frame_replaces_relayd_once(tmp_path):
    """A restart spawned from frame handling (a resend miss, an undecodable
    REQ) while the pump long polls the same relayd exec: the pump then sees
    that exec end too, which must neither restart the new relayd again nor
    count as a relayd exit."""
    target = f"/s/{OWN}/chat/completions"

    async def main():
        upstream = ScriptServer(echo_handler)
        async with LocalRelay(tmp_path, upstream.port) as relay:
            channel = relay.channel
            channel.poll_sec = 25.0
            await relay.replay([raw_post(target, b'{"n":0}')])
            pid = channel.hello["pid"]
            channel._spawn(channel.restart(channel._run))
            await new_instance(channel, pid, 30)
            await asyncio.sleep(3.0)
            after = await relay.replay([raw_post(target, b'{"n":1}')])
            await channel.idle()
            stats = channel.stats()
            starts = sum(1 for argv in relay.broker.argv_log if "run" in argv)
            stale = await channel.restart(C._Reader("gone", "run"))  # an exec already replaced: no op
            stats_after_stale = channel.stats()["restarts"]
        upstream.stop()
        return after, stats, starts, stale, stats_after_stale

    after, stats, starts, stale, stats_after_stale = run(main())
    assert after[0]["status"] == 200 and stale is None and stats_after_stale == 1
    assert stats["restarts"] == 1 and starts == 2 and stats["fault_kinds"] == {}, stats


def test_cancel_in_the_same_read_as_its_req_leaves_no_open_call():
    """REQ and CANCEL decoded in one read: the call task is cancelled before
    its first step and must still leave the open calls (``idle()``)."""
    class NoBroker:
        pass

    async def main():
        channel = C.RelayChannel(NoBroker(), "env", "exec-x", "http://127.0.0.1:9", OWN)
        payload = F.req_payload("POST", f"/s/{OWN}/chat/completions", "HTTP/1.1", ["Host: h"], b"{}", [])
        channel._on_line(F.encode_line(1, "REQ", "1", payload))
        channel._on_line(F.encode_line(2, "CANCEL", "1", F.dumps({"why": "client closed"})))
        return await channel.idle(2.0), dict(channel._calls), channel.stats()

    idle, calls, stats = run(main())
    assert idle and calls == {} and stats["cancels"] == 1 and stats["calls"] == 0


def test_fault_reports_are_bounded_per_kind():
    """Frames come from a sandbox whose agent is root: forged frames can
    raise any number of faults, but only the first few of a kind reach
    ``on_fault`` (the backend's records); all are counted."""
    seen = []
    channel = C.RelayChannel(object(), "env", "exec-x", "http://127.0.0.1:9", OWN, on_fault=seen.append)
    for i in range(3 * C.FAULT_REPORTS_PER_KIND):
        channel.fault("req_refused", rid=i)
    channel.fault("relayd_exit", exit_code=137)
    kinds = Counter(record["kind"] for record in seen)
    assert kinds == {"req_refused": C.FAULT_REPORTS_PER_KIND, "relayd_exit": 1}
    assert seen[C.FAULT_REPORTS_PER_KIND - 1].get("further_reports_suppressed") is True
    stats = channel.stats()
    assert stats["fault_kinds"] == {"relayd_exit": 1, "req_refused": 3 * C.FAULT_REPORTS_PER_KIND}
    assert stats["faults"] == 3 * C.FAULT_REPORTS_PER_KIND + 1


def test_channel_over_the_backend_async_broker(tmp_path):
    """Interface I1 and I2 together: the channel driven through WP2's
    ``AsyncBroker`` (the object the backend passes to ``launch``), here
    wrapping the local broker stand in."""
    try:
        from d153nel.broker import AsyncBroker
    except Exception as error:  # noqa: BLE001
        pytest.skip(f"d153nel.broker not importable: {error}")
    target = f"/s/{OWN}/chat/completions"
    big = json.dumps({"content": base64.b64encode(os.urandom(90_000)).decode()}).encode()

    def handler(index, req):
        return json_answer(big) if index == 1 else echo_handler(index, req)

    async def main():
        upstream = ScriptServer(handler)
        local = LocalBroker()
        broker = AsyncBroker(local, threads=16)
        relay_port = free_port()
        channel = await C.RelayChannel.launch(
            broker, "local-env", f"http://127.0.0.1:{upstream.port}", OWN, python=PY311,
            relayd=str(tmp_path / "sb/opt/d153/relayd.py"), run_dir=str(tmp_path / "sb/opt/d153/run"),
            port=relay_port, heartbeat=0.5, poll_sec=2.0)
        task = asyncio.get_running_loop().create_task(channel.run())
        await channel.wait_ready(30)
        results = await asyncio.to_thread(P.replay, "127.0.0.1", relay_port,
                                          [raw_post(target, b'{"n":%d}' % i) for i in range(3)])
        await channel.idle()
        stats = await channel.close()
        await asyncio.wait_for(task, 30)
        local.close()
        broker.close()
        upstream.stop()
        return results, stats, broker.counters

    results, stats, counters = run(main())
    assert [r["status"] for r in results] == [200, 200, 200]
    assert base64.b64decode(results[1]["raw_b64"]).split(b"\r\n\r\n", 1)[1] == big
    assert stats["option_a"] == 2 and stats["option_b"] == 1 and stats["faults"] == 0
    assert counters["calls"] > 0


def test_keep_alive_reuse_and_idle_close(tmp_path):
    """relayd keeps a connection for the next request and closes it after
    the idle keep alive time, as uvicorn does (5 s by default; 1 s here);
    like uvicorn, it starts that timer only after a response, so a new
    connection may wait longer before its first request."""
    target = f"/s/{OWN}/chat/completions"

    async def main():
        upstream = ScriptServer(echo_handler)
        async with LocalRelay(tmp_path, upstream.port, keepalive=1.0) as relay:
            def client():
                sock = socket.create_connection(("127.0.0.1", relay.relay_port), timeout=30)
                time.sleep(1.6)  # longer than the keep alive time, before the first request
                answers = []
                for i in range(2):
                    sock.sendall(base64.b64decode(raw_post(target, b'{"k":%d}' % i)["raw_b64"]))
                    answers.append(P.read_answer(sock, "POST"))
                time.sleep(1.6)
                closed = sock.recv(1) == b""
                sock.close()
                return answers, closed

            answers, closed = await asyncio.to_thread(client)
            await asyncio.sleep(0.8)
            await relay.channel.idle()
            stats = relay.channel.stats()
        upstream.stop()
        return answers, closed, stats

    answers, closed, stats = run(main())
    assert [int(a.split(b" ", 2)[1]) for a in answers] == [200, 200]
    assert closed and stats["relayd"]["accepted"] == 1 and stats["calls"] == 2


def test_t3_transparency_offline_stand_in(tmp_path):
    """T3 without the proxy: the 215 recorded OpenHands requests, replayed
    directly and through relayd to an endpoint answering the recorded
    client responses, arrive with identical bytes and get identical bytes
    back (equal to the recording)."""
    records = read_xz_jsonl(FIXTURES / "openhands" / "client.jsonl.xz")

    def recorded(index, req):
        response = records[index]["response"]
        return (R._status_line(response["status"]), [f"{k}: {v}" for k, v in response["headers"]],
                base64.b64decode(response["body_b64"]))

    async def main():
        direct_server = ScriptServer(recorded)
        direct = await asyncio.to_thread(P.replay, "127.0.0.1", direct_server.port, records)
        direct_server.stop()
        relay_server = ScriptServer(recorded)
        async with LocalRelay(tmp_path, relay_server.port) as relay:
            relayed = await relay.replay(records)
            await relay.channel.idle()
            stats = relay.channel.stats()
        relay_server.stop()
        return direct, direct_server.requests, relayed, relay_server.requests, stats

    direct, direct_reqs, relayed, relay_reqs, stats = run(main())
    assert len(direct) == len(relayed) == 215
    assert direct_reqs == relay_reqs and len(relay_reqs) == 215
    for record, raw in zip(records, relay_reqs):
        assert raw.split(b"\r\n\r\n", 1)[1] == base64.b64decode(record["body_b64"])
    assert [r["raw_b64"] for r in direct] == [r["raw_b64"] for r in relayed]
    for record, result in zip(records, relayed):
        assert base64.b64decode(result["raw_b64"]).split(b"\r\n\r\n", 1)[1] == \
            base64.b64decode(record["response"]["body_b64"])
    assert stats["calls"] == 215 and stats["faults"] == 0 and stats["option_b"] == 0
    assert Counter(r["status"] for r in relayed) == Counter({200: 199, 429: 15, 500: 1})


# T3 through the real NeMo Evaluator proxy.


def proxy_kwargs():
    path = os.environ.get("D153_RELAY_PROXY_KWARGS")
    if not path:
        return None
    kwargs = json.loads(Path(path).read_text())
    manifest = json.loads((FIXTURES / "manifest.json").read_text())
    digest = hashlib.sha256(json.dumps(kwargs, sort_keys=True).encode()).hexdigest()
    assert digest == manifest["proxy_arguments_sha256"]["openhands"], "proxy arguments are not the recording's"
    return kwargs


def nel_available() -> bool:
    try:
        import nemo_evaluator.adapters.proxy  # noqa: F401
    except Exception:  # noqa: BLE001
        return False
    return True


def recorded_model(upstream_records: list) -> ScriptServer:
    """A scripted model answering the recorded upstream responses in order
    (the request count restarts when ``requests`` is cleared)."""
    def answer(index, req):
        response = upstream_records[index]["response"]
        return (R._status_line(response["status"]), [f"{k}: {v}" for k, v in response["headers"]],
                base64.b64decode(response["body_b64"]))

    return ScriptServer(answer)


class NelStack:
    """A fresh NeMo Evaluator adapter proxy built from the recording's
    arguments (only the upstream URL and the port differ; no traffic store,
    as in the recording) in front of ``model``. One model serves both runs,
    so the upstream requests (Host header included) compare byte for byte."""

    def __init__(self, kwargs: dict, model: ScriptServer) -> None:
        from nemo_evaluator.adapters.proxy import start_adapter_proxy

        self.model = model
        model.requests = []
        args = {k: v for k, v in kwargs.items() if k != "model_traffic_store_id"}
        args.update(upstream_url=f"http://127.0.0.1:{model.port}/v1/chat/completions", port=free_port(),
                    listen_host="127.0.0.1")
        self.proxy = start_adapter_proxy(**args)
        self.port = self.proxy.port

    def stop(self) -> list:
        self.proxy.stop()
        return list(self.model.requests)


def compare_t3(records, upstream_records, direct, direct_up, relayed, relay_up) -> dict:
    assert len(direct) == len(relayed) == len(records)
    assert len(direct_up) == len(relay_up) == len(upstream_records)
    bodies = lambda raws: [raw.split(b"\r\n\r\n", 1)[1] for raw in raws]  # noqa: E731
    assert bodies(direct_up) == bodies(relay_up), "upstream bodies differ"
    assert direct_up == relay_up, "upstream requests differ"
    assert bodies(relay_up) == [base64.b64decode(r["body_b64"]) for r in upstream_records], \
        "upstream bodies differ from the recording"
    norm = lambda results: [normalize_date(base64.b64decode(r["raw_b64"])) for r in results]  # noqa: E731
    assert norm(direct) == norm(relayed), "client responses differ"
    recorded = [base64.b64decode(r["response"]["body_b64"]) for r in records]
    assert [n.split(b"\r\n\r\n", 1)[1] for n in norm(relayed)] == recorded
    return {"requests": len(records), "upstream": len(relay_up),
            "statuses": dict(Counter(r["status"] for r in relayed))}


@pytest.mark.skipif(not (os.environ.get("D153_RELAY_PROXY_KWARGS") and nel_available()),
                    reason="needs D153_RELAY_PROXY_KWARGS and nemo_evaluator importable")
def test_t3_transparency_through_the_nel_proxy_local(tmp_path):
    kwargs = proxy_kwargs()
    records = read_xz_jsonl(FIXTURES / "openhands" / "client.jsonl.xz")
    upstream = read_xz_jsonl(FIXTURES / "openhands" / "upstream.jsonl.xz")

    async def main():
        model = recorded_model(upstream)
        stack = NelStack(kwargs, model)
        direct = await asyncio.to_thread(P.replay, "127.0.0.1", stack.port, records)
        direct_up = stack.stop()
        stack = NelStack(kwargs, model)
        async with LocalRelay(tmp_path, stack.port) as relay:
            relayed = await relay.replay(records)
            await relay.channel.idle()
            stats = relay.channel.stats()
        relay_up = stack.stop()
        model.stop()
        return direct, direct_up, relayed, relay_up, stats

    direct, direct_up, relayed, relay_up, stats = run(main())
    summary = compare_t3(records, upstream, direct, direct_up, relayed, relay_up)
    assert summary["statuses"] == {200: 199, 429: 15, 500: 1}
    assert stats["calls"] == 215 and stats["faults"] == 0


@pytest.mark.skipif(not nel_available(), reason="nemo_evaluator not importable")
def test_status_codes_equal_the_real_proxy_offline(tmp_path):
    from nemo_evaluator.adapters.proxy import start_adapter_proxy

    async def main():
        model = ScriptServer(echo_handler)
        proxy = start_adapter_proxy(upstream_url=f"http://127.0.0.1:{model.port}/v1/chat/completions",
                                    model_id="m", port=free_port(), interceptor_specs=[])
        try:
            direct = await asyncio.to_thread(P.replay, "127.0.0.1", proxy.port, probe_records())
            async with LocalRelay(tmp_path, proxy.port) as relay:
                relayed = await relay.replay(probe_records())
        finally:
            proxy.stop()
            model.stop()
        return direct, relayed, model.requests

    direct, relayed, upstream = run(main())
    assert upstream == []
    for probe, a, b in zip(PROBES + [("GET", "/health close")], direct, relayed):
        assert normalize_date(base64.b64decode(a["raw_b64"])) == normalize_date(base64.b64decode(b["raw_b64"])), probe


# The same checks on the rig: relayd in an E2B sandbox through the real broker.


RIG = os.environ.get("D153_RELAY_RIG") == "1" and bool(os.environ.get("RSI_SANDBOX_SOCKET"))
rig = pytest.mark.skipif(not RIG, reason="needs D153_RELAY_RIG=1 and a broker endpoint (M1 rig job)")
REPORT: dict = {}


def _report(key: str, value) -> None:
    REPORT[key] = value
    path = os.environ.get("D153_RELAY_REPORT")
    if path:
        Path(path).write_text(json.dumps(REPORT, indent=1, sort_keys=True, default=str) + "\n")


class RigSandbox:
    PY = "/opt/miniconda3/bin/python3.11"
    T3_DIR = "/opt/d153/t3"

    def __init__(self) -> None:
        path = os.environ["RSI_SANDBOX_PYTHONPATH"]
        if path not in sys.path:
            sys.path.insert(0, path)
        import rsi_sandbox_client

        self.client = rsi_sandbox_client.SandboxClient()
        self.ref = PINS["images"]["swe"]["ref"]
        started = time.monotonic()
        job = self.client.image_pull(self.ref, "missing")
        view = self.client.follow_job(job)
        assert view["state"] == "succeeded", view
        self.handle = view["result"]["image"]["handle"]
        spec = {"version": 1, "network": "none", "lifetime_sec": 3000, "disk_mb": 20480,
                "services": {"main": {"image": self.handle, "command": ["sleep", "infinity"],
                                      "cpus": PINS["shape"]["cpus"], "memory_mb": PINS["shape"]["memory_mb"]}}}
        self.env_id = self.client.env_create(spec)["env_id"]
        self.client.env_start(self.env_id, 600)
        status = self.client.wait_env(self.env_id, 900)
        assert status["state"] == "ready", status
        self.start_seconds = round(time.monotonic() - started, 1)

    def run(self, argv, *, env=None, timeout=600) -> tuple:
        exec_id = self.client.exec_start(self.env_id, "main", argv, env=env or {}, user="root",
                                         timeout_sec=timeout, merge_stderr=False)
        out, err = [], []
        view = self.client.follow_exec(exec_id, on_output=lambda name, data: (out if name == "stdout" else err)
                                       .append(data))
        return view, b"".join(out), b"".join(err)

    def put_files(self, dest: str, files: dict) -> None:
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w") as archive:
            for name, data in files.items():
                info = tarfile.TarInfo(name)
                info.size = len(data)
                info.mode = 0o644
                archive.addfile(info, io.BytesIO(data))
        staged = self.client.upload_stage(buffer.getvalue())
        self.client.copy_in(self.env_id, "main", dest, staged["stage_id"])

    def destroy(self) -> dict:
        proof = {}
        try:
            self.client.env_destroy(self.env_id)
        finally:
            try:
                self.client.image_release(self.handle)
            except Exception as error:  # noqa: BLE001
                proof["release_error"] = str(error)
        listed = self.client.env_list()
        envs = listed.get("envs", listed) if isinstance(listed, dict) else listed
        proof["env_listed_after_destroy"] = [e for e in (envs or []) if isinstance(e, dict)
                                             and e.get("env_id") == self.env_id and e.get("state") != "removed"]
        return proof


@pytest.fixture(scope="module")
def rig_sandbox():
    box = RigSandbox()
    _report("sandbox", {"image": box.ref, "start_seconds": box.start_seconds, "network": "none"})
    try:
        box.put_files("/opt/d153", C.relay_files())
        box.put_files(RigSandbox.T3_DIR, {
            "replay.py": (RELAY_DIR / "replay.py").read_bytes(),
            "client.jsonl.xz": (FIXTURES / "openhands" / "client.jsonl.xz").read_bytes()})
        yield box
    finally:
        _report("cleanup", box.destroy())


class RigRelay:
    """A channel on the real broker for the rig sandbox."""

    def __init__(self, box: RigSandbox, proxy_port: int, *, sid: str = OWN, **options) -> None:
        self.box = box
        self.proxy_port = proxy_port
        self.sid = sid
        self.options = dict(heartbeat=2.0, **options)

    async def __aenter__(self):
        self.channel = await C.RelayChannel.launch(self.box.client, self.box.env_id,
                                                   f"http://127.0.0.1:{self.proxy_port}", self.sid, **self.options)
        self.task = asyncio.get_running_loop().create_task(self.channel.run())
        await self.channel.wait_ready(120)
        return self

    async def __aexit__(self, *exc):
        await self.channel.close()
        await asyncio.wait_for(self.task, 60)

    async def replay(self, records_path: str, *extra) -> list:
        argv = [RigSandbox.PY, "-I", "-S", f"{RigSandbox.T3_DIR}/replay.py", "--port", str(self.proxy_port),
                "--records", records_path, *extra]
        view, out, err = await asyncio.to_thread(self.box.run, argv, timeout=2400)
        return [json.loads(line) for line in out.decode().splitlines() if line.strip()]


def _records_file(box: RigSandbox, name: str, records: list) -> str:
    data = "".join(json.dumps(r) + "\n" for r in records).encode()
    box.put_files(RigSandbox.T3_DIR, {name: data})
    return f"{RigSandbox.T3_DIR}/{name}"


@rig
def test_rig_stdlib_selftest_in_the_swe_image(rig_sandbox):
    box = rig_sandbox
    view, out, err = box.run([RigSandbox.PY, "-I", "-S", "/opt/d153/relayd.py", "selftest"])
    report = json.loads(out)
    _report("selftest", report)
    assert view["exit_code"] == 0 and report["non_stdlib_modules"] == []
    assert report["python"].startswith("3.11.") and report["flags"] == {"isolated": 1, "no_site": 1}
    view, out, err = box.run([RigSandbox.PY, "-I", "-S", "-c", "import lzma; print('lzma ok')"])
    assert out.strip() == b"lzma ok", err


@rig
@pytest.mark.skipif(not (os.environ.get("D153_RELAY_PROXY_KWARGS") and nel_available()),
                    reason="needs D153_RELAY_PROXY_KWARGS and nemo_evaluator importable")
def test_rig_t3_transparency_through_the_nel_proxy(rig_sandbox):
    """T3 on the target platform: the 215 recorded OpenHands requests sent
    from inside a network none E2B sandbox through relayd and the real NEL
    proxy, against sending them to the same proxy directly."""
    box = rig_sandbox
    kwargs = proxy_kwargs()
    records = read_xz_jsonl(FIXTURES / "openhands" / "client.jsonl.xz")
    upstream = read_xz_jsonl(FIXTURES / "openhands" / "upstream.jsonl.xz")

    async def main():
        model = recorded_model(upstream)
        stack = NelStack(kwargs, model)
        started = time.monotonic()
        direct = await asyncio.to_thread(P.replay, "127.0.0.1", stack.port, records)
        direct_seconds = time.monotonic() - started
        direct_up = stack.stop()
        stack = NelStack(kwargs, model)
        async with RigRelay(box, stack.port, install=False) as relay:
            started = time.monotonic()
            relayed = await relay.replay(f"{RigSandbox.T3_DIR}/client.jsonl.xz")
            relay_seconds = time.monotonic() - started
            await relay.channel.idle()
            stats = relay.channel.stats()
        relay_up = stack.stop()
        model.stop()
        return direct, direct_up, relayed, relay_up, stats, direct_seconds, relay_seconds

    direct, direct_up, relayed, relay_up, stats, d_sec, r_sec = run(main())
    summary = compare_t3(records, upstream, direct, direct_up, relayed, relay_up)
    _report("t3", {**summary, "relay_stats": stats, "direct_seconds": round(d_sec, 1),
                   "relay_seconds": round(r_sec, 1)})
    assert summary["statuses"] == {200: 199, 429: 15, 500: 1}
    assert stats["calls"] == 215 and stats["faults"] == 0


@rig
@pytest.mark.skipif(not nel_available(), reason="nemo_evaluator not importable")
def test_rig_status_codes_equal_the_real_proxy(rig_sandbox):
    from nemo_evaluator.adapters.proxy import start_adapter_proxy

    box = rig_sandbox
    path = _records_file(box, "probes.jsonl", probe_records())
    refused_path = _records_file(box, "refused.jsonl", [raw_post("/s/0123abcd/chat/completions", b"{}"),
                                                         raw_post("/chat/completions", b"{}")])

    async def main():
        model = ScriptServer(echo_handler)
        proxy = start_adapter_proxy(upstream_url=f"http://127.0.0.1:{model.port}/v1/chat/completions",
                                    model_id="m", port=free_port(), interceptor_specs=[])
        try:
            direct = await asyncio.to_thread(P.replay, "127.0.0.1", proxy.port, probe_records())
            async with RigRelay(box, proxy.port, install=False) as relay:
                relayed = await relay.replay(path)
                refused = await relay.replay(refused_path)
                await relay.channel.idle()
                answered_locally = len(probe_records()) + 2  # the probes plus the two refusals
                stats = await settled_stats(relay.channel, lambda s: s["local"] + s["refused"] >= answered_locally)
        finally:
            proxy.stop()
            model.stop()
        return direct, relayed, refused, stats, model.requests

    direct, relayed, refused, stats, upstream = run(main())
    rows = []
    for probe, a, b in zip(PROBES + [("GET", "/health close")], direct, relayed):
        equal = normalize_date(base64.b64decode(a["raw_b64"])) == normalize_date(base64.b64decode(b["raw_b64"]))
        rows.append({"probe": " ".join(probe), "proxy": a["status"], "relay": b["status"], "bytes_equal": equal})
    _report("status_codes", {"rows": rows, "refused": [r["status"] for r in refused], "census": stats["census"]})
    assert all(row["bytes_equal"] for row in rows), rows
    assert [r["status"] for r in refused] == [404, 404] and upstream == []


@rig
def test_rig_scenario_c_relay_faults(rig_sandbox):
    """Scenario C on E2B: an injected stream gap recovered by RESEND, an
    oversized answer through option B, CANCEL, relayd killed and restarted,
    and spill plus tail rotation; transit measured on the Judge clock."""
    box = rig_sandbox
    target = f"/s/{OWN}/chat/completions"
    big = json.dumps({"content": base64.b64encode(os.urandom(200_000)).decode()}).encode()

    def handler(index, req):
        case = next((h.split(":", 1)[1].strip() for h in req.headers if F.header_name(h) == "x-case"), "")
        if case == "big":
            return json_answer(big)
        if case == "slow":
            return ("delay", 6.0, json_answer(b'{"late":true}'))
        return echo_handler(index, req)

    plain = _records_file(box, "plain.jsonl", [raw_post(target, b'{"n":%d}' % i) for i in range(5)])
    large = _records_file(box, "large.jsonl", [raw_post(target, b'{"big":1}', ["X-Case: big"])])
    slow = _records_file(box, "slow.jsonl", [raw_post(target, b'{"slow":1}', ["X-Case: slow"])])
    bodies = [json.dumps({"i": i, "x": base64.b64encode(os.urandom(3000)).decode()}).encode() for i in range(30)]
    spill = _records_file(box, "spill.jsonl", [raw_post(target, body) for body in bodies])
    results: dict = {}

    async def main():
        upstream = ScriptServer(handler)
        async with RigRelay(box, upstream.port, install=False) as relay:
            results["warm"] = await relay.replay(plain)
            relay.channel.inject_gap(1)
            results["gap"] = await relay.replay(plain)
            results["big"] = await relay.replay(large)
            results["cancel"] = await relay.replay(slow, "--close-after-send", "0")
            await asyncio.sleep(8)
            pid = relay.channel.hello["pid"]
            pending = asyncio.ensure_future(relay.replay(slow))
            await asyncio.sleep(2.5)
            await asyncio.to_thread(box.run, ["/bin/kill", "-9", str(pid)])
            results["killed"] = await pending
            await new_instance(relay.channel, pid, 120)
            results["after_kill"] = await relay.replay(plain)
            await relay.channel.idle()
            results["stats"] = relay.channel.stats()
            results["new_pid"] = relay.channel.hello["pid"]
        async with RigRelay(box, upstream.port, install=False, rotate_at=40_000, tail_limit=30_000) as relay:
            results["spill"] = await relay.replay(spill)
            await relay.channel.idle()
            results["spill_stats"] = relay.channel.stats()
        upstream.stop()
        results["upstream_disconnects"] = upstream.disconnects

    run(main())
    stats, spill_stats = results["stats"], results["spill_stats"]
    _report("scenario_c", {"stats": stats, "spill_stats": spill_stats,
                           "statuses": {k: [r.get("status", r.get("error")) for r in v]
                                        for k, v in results.items() if isinstance(v, list)}})
    assert all(r.get("status") == 200 for r in results["warm"] + results["gap"] + results["after_kill"])
    assert stats["gaps"] >= 1 and stats["resends"] >= 1
    assert base64.b64decode(results["big"][0]["raw_b64"]).split(b"\r\n\r\n", 1)[1] == big
    assert stats["option_b"] >= 1
    assert stats["cancels"] == 1 and results["upstream_disconnects"] >= 1
    assert "error" in results["killed"][0] and stats["restarts"] == 1
    for body, result in zip(bodies, results["spill"]):
        assert json.loads(base64.b64decode(result["raw_b64"]).split(b"\r\n\r\n", 1)[1])["sha256"] == F.sha256(body)
    assert spill_stats["spills"] == 1 and spill_stats["tails"] >= 2 and spill_stats["faults"] == 0


LIVE_CLIENT = r"""
import json, sys, time
if len(sys.argv) > 3:
    sys.path.insert(0, sys.argv[3])
import openai

port, sid = int(sys.argv[1]), sys.argv[2]
client = openai.OpenAI(base_url=f"http://127.0.0.1:{port}/s/{sid}", api_key="placeholder", max_retries=2,
                       timeout=3600.0)
tools = [{"type": "function", "function": {"name": "terminal", "parameters": {
    "type": "object", "properties": {"command": {"type": "string"}}, "required": ["command"]}}}]
out = []
for i, pause in enumerate([0, 0, 6, 0, 7, 0]):
    time.sleep(pause)
    raw = client.chat.completions.with_raw_response.create(
        model="m", messages=[{"role": "user", "content": f"call {i}"}], tools=tools, temperature=0.7)
    out.append({"i": i, "status": raw.status_code, "body": raw.parse().model_dump(mode="json")})
print(json.dumps(out, sort_keys=True))
"""


def completion(index: int) -> bytes:
    return json.dumps({
        "id": f"chatcmpl-{index}", "object": "chat.completion", "created": 1791115848, "model": "m",
        "choices": [{"index": 0, "finish_reason": "tool_calls", "message": {
            "role": "assistant", "content": "", "reasoning_content": f"think {index}",
            "tool_calls": [{"id": f"call-{index}", "type": "function",
                            "function": {"name": "terminal", "arguments": json.dumps({"command": f"echo {index}"})}}]}}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}}, separators=(",", ":")).encode()


def live_handler(index, req):
    if index == 4:  # the first try of call 4: a retryable 429, as the turn cap or vLLM would send
        body = b'{"error":{"message":"busy","type":"rate_limit","code":429}}'
        status, lines, body = json_answer(body, 429)
        return status, lines + ["retry-after: 1"], body
    return json_answer(completion(index))


@rig
@pytest.mark.skipif(not os.environ.get("D153_RELAY_OPENAI_TARGET"), reason="needs D153_RELAY_OPENAI_TARGET")
def test_rig_live_openai_client_through_relayd(rig_sandbox, tmp_path):
    """The OpenAI Python client (2.46.0, httpx 0.28.1) in the network none
    sandbox calls relayd: keep alive reuse, relayd's 5 s idle close (as
    uvicorn) and a 429 retry. The requests the upstream sees equal those of
    the same client run directly, except the client's Python version header."""
    box = rig_sandbox
    target_dir = Path(os.environ["D153_RELAY_OPENAI_TARGET"])
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        archive.add(str(target_dir), arcname="oai")
        info = tarfile.TarInfo("live_client.py")
        data = LIVE_CLIENT.encode()
        info.size, info.mode = len(data), 0o644
        archive.addfile(info, io.BytesIO(data))
    staged = box.client.upload_stage(buffer.getvalue())
    box.client.copy_in(box.env_id, "main", RigSandbox.T3_DIR, staged["stage_id"])
    script = tmp_path / "live_client.py"

    async def main():
        upstream = ScriptServer(live_handler)
        script.write_text(LIVE_CLIENT)
        direct = await asyncio.to_thread(subprocess.run, [sys.executable, str(script), str(upstream.port), OWN],
                                         capture_output=True, text=True, timeout=600)
        direct_reqs = list(upstream.requests)
        upstream.requests = []
        async with RigRelay(box, upstream.port, install=False) as relay:
            view, out, err = await asyncio.to_thread(
                box.run, [RigSandbox.PY, "-I", "-S", f"{RigSandbox.T3_DIR}/live_client.py", str(upstream.port), OWN,
                          f"{RigSandbox.T3_DIR}/oai"], timeout=600)
            await relay.channel.idle()
            await asyncio.sleep(2.5)  # one more heartbeat with relayd's connection count
            stats = relay.channel.stats()
        upstream.stop()
        return direct, direct_reqs, view, out, err, list(upstream.requests), stats

    direct, direct_reqs, view, out, err, relay_reqs, stats = run(main())
    assert direct.returncode == 0, direct.stderr[-2000:]
    assert view["exit_code"] == 0, err.decode()[-2000:]

    def strip(raw: bytes) -> bytes:
        return re.sub(rb"(?mi)^x-stainless-runtime-version: [^\r]*\r\n", b"", raw)

    _report("live_client", {"direct_requests": len(direct_reqs), "relay_requests": len(relay_reqs),
                            "relay_stats": stats, "sandbox_python_header": re.findall(
                                rb"(?mi)^x-stainless-runtime-version: ([^\r]*)", relay_reqs[0])[0].decode()})
    assert json.loads(direct.stdout) == json.loads(out)
    assert len(relay_reqs) == len(direct_reqs) == 7
    assert [strip(r) for r in relay_reqs] == [strip(r) for r in direct_reqs]
    assert stats["calls"] == 7 and stats["faults"] == 0
    # The pauses of 6 s and 7 s outlast relayd's 5 s idle keep alive, so the
    # client opened new connections (httpx reconnects transparently).
    assert stats["relayd"]["accepted"] >= 3, stats["relayd"]
