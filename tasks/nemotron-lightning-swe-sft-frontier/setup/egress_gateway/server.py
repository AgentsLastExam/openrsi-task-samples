"""The gateway process: listeners, authentication, routing, /receipts and access logs."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import signal
import ssl
import time
from urllib.parse import parse_qs, unquote

from . import agent, arxiv, chatgpt, envroute, gate, hf, pypi, teacher, transcript
from .config import ROLES
from .policy import DataPolicy
from .signing import canonical_json, load_signer
from .state import State, pack_le
from .wire import READER_LIMIT, HttpError, Upstream, read_request, send_simple

SNAPSHOT_KEEP = 5


class Ctx:
    def __init__(self, route):
        self.route = route
        self.token_name = None
        self.role = None
        self.status = None
        self.label = None
        self.response = None
        self.extra = None


def presented_token(headers):
    auth = headers.get("authorization") or ""
    scheme, _, value = auth.partition(" ")
    if scheme.lower() == "bearer" and value.strip():
        return value.strip()
    if scheme.lower() == "basic" and value.strip():
        try:
            return base64.b64decode(value.strip()).decode("utf-8").partition(":")[2] or None
        except (ValueError, UnicodeDecodeError):
            return None
    for name in ("x-api-key", "api-key"):
        if headers.get(name):
            return headers.get(name).strip()
    return None


class Gateway:
    def __init__(self, config, *, policy=None, signer=None):
        self.config = config
        self.policy = policy or DataPolicy(config.data_policy, config.build_assets, config.judge_policy)
        self.signer = signer or load_signer(config.signing_key_file)
        self.state = State(config.state_dir, self.signer, self.policy)
        self.upstream = Upstream(proxy=config.upstream_proxy, cafile=config.cafile)
        # The operator only full transcript of the agent route (None when not enabled).
        self.transcript = None
        if config.agent_enabled and config.transcript_enabled:
            self.transcript = transcript.TranscriptWriter(
                config.transcript_dir, segment_bytes=config.transcript_segment, max_total_bytes=config.transcript_max_total,
                max_backlog_bytes=config.transcript_max_backlog, compress=config.transcript_compress,
                when_full=config.transcript_when_full, strip_headers=config.agent_strip_headers)
        # The ChatGPT login of the agent route (agent.auth chatgpt): owned, used and refreshed only here.
        self.chatgpt = None
        if config.agent_enabled and config.agent_auth == "chatgpt":
            self.chatgpt = chatgpt.TokenStore(config.agent_auth_file, config.agent_chatgpt, self.upstream,
                                              lambda event, **fields: self.state.log("events", event=event, **fields))
        self.servers = []
        self.snapshot_lock = asyncio.Lock()
        self.agent = agent.AgentRoute(self)
        self.hf = hf.HfRoute(self)
        self.teacher = teacher.TeacherRoute(self)
        self.pypi = pypi.PypiRoute(self)
        self.arxiv = arxiv.ArxivRoute(self)
        self.gate = gate.GateRoutes(self)
        self.envroute = envroute.EnvRoute(self)
        self.connections = set()
        self.check_readers()

    def check_readers(self):
        try:
            import pyarrow.parquet  # noqa: F401
        except ImportError:
            self.state.log("events", event="warning", message="pyarrow is not importable: parquet and arrow files get no row index")

    # Lifecycle.

    def server_context(self):
        if not self.config.tls_cert:
            return None
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_cert_chain(self.config.tls_cert, self.config.tls_key)
        context.set_alpn_protocols(["http/1.1"])
        return context

    async def start(self):
        context = self.server_context()
        main = await asyncio.start_server(lambda r, w: self.connection(r, w, tls=context is not None),
                                          self.config.host, self.config.port, ssl=context, limit=READER_LIMIT)
        self.servers.append(main)
        if self.config.connect_port is not None:
            extra = await asyncio.start_server(lambda r, w: self.connection(r, w, tls=False, proxy_only=True),
                                               self.config.connect_host or self.config.host, self.config.connect_port,
                                               limit=READER_LIMIT)
            self.servers.append(extra)
        self.state.log("events", event="start", policy_sha256=self.policy.sha256, key_id=self.signer.key_id,
                       tls=context is not None, agent=self.config.agent_enabled and self.config.agent_provider,
                       agent_auth=self.config.agent_auth, hf=self.config.hf_enabled, hf_models=self.config.hf_models,
                       pypi=self.config.pypi_enabled, arxiv=self.config.arxiv_enabled,
                       teachers=sorted(self.config.teachers), gate=self.config.gate_open(),
                       **({"envroute": True} if self.config.envroute_enabled else {}),
                       transcript=self.transcript.session if self.transcript else None,
                       # only with a ChatGPT login, so that other gateways keep their start record unchanged
                       **({"allowed_models": self.config.agent_allowed_models or None,
                           "chatgpt": self.chatgpt.status()} if self.chatgpt else {}))
        if self.chatgpt is not None:
            self.chatgpt.start()
        return self

    @property
    def ports(self):
        return [s.sockets[0].getsockname()[1] for s in self.servers]

    async def close(self):
        for server in self.servers:
            server.close()
        for writer in list(self.connections):
            writer.close()
        for server in self.servers:
            try:
                await asyncio.wait_for(server.wait_closed(), 5)
            except asyncio.TimeoutError:
                pass
        if self.chatgpt is not None:
            await self.chatgpt.close()  # a refresh in flight is finished and written back first
        await self.hf.aclose()
        await self.teacher.aclose()
        if self.transcript is not None:
            await asyncio.to_thread(self.transcript.close)
            if self.transcript.error:
                self.state.log("events", event="transcript_error", error=self.transcript.error,
                               dropped=dict(self.transcript.dropped))
        self.state.log("events", event="stop")
        self.state.close()

    def reload(self):
        try:
            self.config.reload_mutable()
        except Exception as exc:  # noqa: BLE001  (a bad file keeps the running values)
            self.state.log("events", event="reload_failed", error=f"{type(exc).__name__}: {exc}")
            return False
        self.state.log("events", event="reload", tokens=len(self.config.tokens), gate=self.config.gate_open())
        return True

    def public_base(self, req):
        if self.config.public_base_url:
            return self.config.public_base_url
        host = req.headers.get("host") or f"{self.config.host}:{self.config.port}"
        return ("https://" if req.tls else "http://") + host

    def load_receipt(self, receipt_id):
        path = self.state.receipt_path(receipt_id)
        return json.loads(path.read_bytes()) if path else None

    # Connections.

    async def connection(self, reader, writer, *, tls, proxy_only=False):
        self.connections.add(writer)
        peer = writer.get_extra_info("peername")
        try:
            while True:
                try:
                    req = await asyncio.wait_for(read_request(reader, writer, tls=tls, peer=peer), 300)
                except asyncio.TimeoutError:
                    break
                except HttpError as exc:
                    await send_simple(writer, exc.status, json.dumps({"error": exc.message}).encode(), close=True)
                    break
                if req is None:
                    break
                keep = await self.dispatch(req, proxy_only=proxy_only)
                if not keep:
                    break
        except (ConnectionError, asyncio.IncompleteReadError, OSError):
            pass
        finally:
            self.connections.discard(writer)
            try:
                writer.close()
            except Exception:  # noqa: BLE001
                pass

    async def dispatch(self, req, proxy_only=False):
        started = time.monotonic()
        route = "connect" if req.method == "CONNECT" else ("forward" if not req.target.startswith("/") else
                                                             (req.path.split("/") + [""])[1] or "root")
        ctx = Ctx(route)
        keep = False
        try:
            if route == "connect":
                keep = await self.gate.connect(req, ctx)
            elif route == "forward":
                keep = await self.gate.forward(req, ctx)
            elif proxy_only:
                raise HttpError(404, "this listener is the gate proxy only")
            elif req.path == "/healthz":
                ctx.status = 200
                await send_simple(req.writer, 200, b"ok\n", "text/plain", version=req.version)
                keep = req.keep_alive
            elif route == "pypi-asof":
                keep = await self.gate.pypi(req, ctx, req.path[len("/pypi-asof/"):])
            elif route in ("agent", "hf", "teacher", "receipts", "pypi", "arxiv", "envroute"):
                found = self.config.authenticate(presented_token(req.headers))
                if found is None:
                    raise HttpError(401, "a gateway token is required", headers=[("WWW-Authenticate", 'Bearer realm="d153"')])
                ctx.token_name, ctx.role = found
                if route not in ROLES[ctx.role]:
                    raise HttpError(403, "this token may not use this route")
                rest = req.target[len("/" + route):].lstrip("/")
                if route == "agent":
                    keep = await self.agent.handle(req, ctx, rest)
                elif route == "hf":
                    keep = await self.hf.handle(req, ctx, "/" + req.path[len("/hf"):].lstrip("/"))
                elif route == "pypi":
                    keep = await self.pypi.handle(req, ctx, req.target[len("/pypi"):].lstrip("/"))
                elif route == "arxiv":
                    keep = await self.arxiv.handle(req, ctx, req.target[len("/arxiv"):].lstrip("/"))
                elif route == "envroute":
                    keep = await self.envroute.handle(req, ctx, req.target[len("/envroute"):].lstrip("/"))
                elif route == "teacher":
                    name, _, sub = req.path[len("/teacher/"):].partition("/")
                    keep = await self.teacher.handle(req, ctx, unquote(name), sub.strip("/"))
                else:
                    keep = await self.receipts(req, ctx, req.path[len("/receipts"):].strip("/"))
            else:
                raise HttpError(404, "not found")
            if keep and req.body.mode != "none" and not req.body.done:
                await req.body.drain()
        except HttpError as exc:
            ctx.status = exc.status
            keep = await self.send_error(req, ctx, exc)
        except (ConnectionError, asyncio.IncompleteReadError, OSError, asyncio.TimeoutError) as exc:
            ctx.status = ctx.status or 502
            ctx.extra = {"error": type(exc).__name__}
            keep = False
        except Exception as exc:  # noqa: BLE001  (never let one request kill the process)
            ctx.status = 500
            ctx.extra = {"error": f"{type(exc).__name__}: {exc}"}
            self.state.log("events", event="internal_error", route=route, error=f"{type(exc).__name__}: {exc}")
            keep = await self.send_error(req, ctx, HttpError(500, "internal gateway error"))
        path = req.path
        if route == "pypi-asof":
            path = "/pypi-asof/<token>" + ("/" + req.path.split("/", 3)[3] if req.path.count("/") >= 3 else "")
        self.state.log("access", route=route, method=req.method, path=path if route not in ("connect", "forward") else req.target,
                       status=ctx.status, token=ctx.token_name, label=ctx.label, ms=round(1000 * (time.monotonic() - started), 1),
                       sent=ctx.response.sent if ctx.response else None, extra=ctx.extra)
        return keep

    async def send_error(self, req, ctx, exc):
        if ctx.response is not None and ctx.response.started:
            return False
        if exc.body is not None:
            body = exc.body
        elif exc.content_type.startswith("text/"):
            body = (exc.message + "\n").encode()
        elif ctx.route == "hf":
            body = json.dumps({"error": exc.message}).encode()
        else:
            body = json.dumps({"error": {"message": exc.message, "type": "d153_gateway", "code": exc.code}}).encode()
        try:
            out = await send_simple(req.writer, exc.status, body, exc.content_type, exc.headers, version=req.version,
                                    head=req.method == "HEAD", close=exc.status >= 500 or req.body.mode == "chunked")
        except (ConnectionError, OSError):
            return False
        return not out.close_after and req.keep_alive and (req.body.done or req.body.mode == "none")

    # /receipts.

    async def receipts(self, req, ctx, rest):
        if rest == "pubkey" and req.method == "GET":
            data = {"public_key": self.signer.public_key.hex(), "key_id": self.signer.key_id, "algorithm": "ed25519",
                    "policy_sha256": self.policy.sha256}
            ctx.status = 200
            await send_simple(req.writer, 200, json.dumps(data).encode(), version=req.version)
            return req.keep_alive
        if rest == "agent-snapshot" and req.method == "POST":
            if ctx.role != "work":
                raise HttpError(403, "only the Work token takes agent route snapshots")
            receipt = await self.snapshot()
            ctx.status = 200
            await send_simple(req.writer, 200, canonical_json(receipt).encode("utf-8"), version=req.version)
            return req.keep_alive
        if rest == "file" and req.method == "GET":
            query = parse_qs(req.query)
            identity = (query.get("repo_type", ["dataset"])[0], query.get("repo", [""])[0], query.get("revision", [""])[0],
                        query.get("path", [""])[0])
            try:
                wait = float(query.get("wait", ["0"])[0])
            except ValueError:
                wait = 0.0
            receipt, status = await self.hf.receipt_for(identity, wait)
            if receipt is None:
                code = 202 if status == "pending" else (502 if status.startswith("failed") else 404)
                ctx.status = code
                await send_simple(req.writer, code, json.dumps({"status": status}).encode(), version=req.version)
                return req.keep_alive
            ctx.status = 200
            await send_simple(req.writer, 200, canonical_json(receipt).encode("utf-8"), version=req.version)
            return req.keep_alive
        if req.method != "GET":
            raise HttpError(405, "method not allowed")
        receipt_id, dot, suffix = rest.partition(".")
        suffix = "." + suffix if dot else ".json"
        if suffix not in (".json", ".rows", ".shingles", ".response", ".request"):
            raise HttpError(404, "not found")
        path = self.state.receipt_path(receipt_id, suffix)
        if path is None:
            raise HttpError(404, "no such receipt")
        data = path.read_bytes()
        ctx.status = 200
        await send_simple(req.writer, 200, data, "application/json" if suffix in (".json", ".response", ".request")
                          else "application/octet-stream", version=req.version)
        return req.keep_alive

    async def snapshot(self):
        """A signed cumulative snapshot of the agent route shingles."""
        async with self.snapshot_lock:
            values, completions = await asyncio.to_thread(self.state.agent.merged)
            data = await asyncio.to_thread(pack_le, values)
            fields = {"id": self.state.new_id("snap"), "kind": "agent_snapshot", "ts": round(time.time(), 3),
                      "completions": completions,
                      "shingles": {"count": len(values), "sha256": hashlib.sha256(data).hexdigest(), "scheme": "d153-shingle-1"},
                      "policy_sha256": self.policy.sha256, "gateway": "d153-egress/1"}
            receipt = self.state.issue(fields, {".shingles": data})
            self.state.log("events", event="agent_snapshot", receipt_id=receipt["id"], completions=completions, count=len(values))
            snaps = sorted(self.state.receipts_dir.glob("snap-*.shingles"), key=lambda p: p.stat().st_mtime)
            for old in snaps[:-SNAPSHOT_KEEP]:
                old.unlink(missing_ok=True)
            return receipt


async def serve(config):
    gw = await Gateway(config).start()
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    loop.add_signal_handler(signal.SIGHUP, gw.reload)
    if gw.chatgpt is not None:  # an operator check that refreshing the ChatGPT login works: one refresh now
        loop.add_signal_handler(signal.SIGUSR1, lambda: loop.create_task(gw.chatgpt.force_refresh()))
    print(json.dumps({"listening": gw.ports, "key_id": gw.signer.key_id, "policy_sha256": gw.policy.sha256}), flush=True)
    await stop.wait()
    await gw.close()
