"""The route's HTTP service. Only the egress gateway reaches it (a loopback listener by default).

Every request but ``/healthz`` carries ``Authorization: Bearer <token>`` of a
token whose sha256 the route configuration lists (role ``gateway``: the
gateway's forwarding token; role ``operator``). Paths:

    GET  /healthz
    GET  /status                                  model, budget left, chains, limits, sandboxes
    GET  /pubkey                                  the receipt key (hex) and its key id
    POST /generate                                {"parent": ENV_ID, "direction": "harder"|"simpler"}
    POST /build                                   {"receipt": ID} or {"receipt": ID, "task": NAME}
    POST /chains/<chain>/revise                   {"direction": "harder"|"simpler"}
    GET  /chains/<chain>?wait=S                   the chain (long poll of at most 50 s)
    GET  /environments/<env>/task.tar.gz          the admitted task tree
    GET  /environments/<env>/report.json          its admission report
    GET  /environments/<env>/receipt.json         its signed receipt

Bodies are checked by ``schema.py`` (exact keys, no free text) before the core
sees them. Errors are JSON ``{"error": {"code": ..., "message": ...}}``.
"""
from __future__ import annotations

import asyncio
import json
import re
from urllib.parse import parse_qs

from egress_gateway.wire import READER_LIMIT, HttpError, read_request, send_simple

from . import schema
from .service import RouteError

CHAIN_PATH = re.compile(r"^/chains/(chn-[0-9]{10}-[0-9a-f]{12})(/revise)?$")
ENV_PATH = re.compile(r"^/environments/(env-[0-9]{10}-[0-9a-f]{12})/(task\.tar\.gz|report\.json|receipt\.json)$")


def body_of(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False).encode("utf-8")


def error_body(code, message):
    return body_of({"error": {"code": code, "message": message}})


class RouteServer:
    def __init__(self, cfg, route):
        self.cfg = cfg
        self.route = route
        self.server = None

    async def start(self):
        self.server = await asyncio.start_server(self.connection, self.cfg.host, self.cfg.port, limit=READER_LIMIT)
        return self

    @property
    def port(self):
        return self.server.sockets[0].getsockname()[1]

    async def close(self):
        if self.server is not None:
            self.server.close()
            await self.server.wait_closed()

    async def connection(self, reader, writer):
        try:
            while True:
                try:
                    req = await asyncio.wait_for(read_request(reader, writer, tls=False, peer=None), 300)
                except (asyncio.TimeoutError, HttpError):
                    break
                if req is None:
                    break
                status, body, ctype = await self.handle(req)
                await send_simple(writer, status, body, ctype, version=req.version)
                if not req.keep_alive:
                    break
        except (ConnectionError, asyncio.IncompleteReadError, OSError):
            pass
        finally:
            writer.close()

    def authenticate(self, req):
        value = req.headers.get("authorization") or ""
        scheme, _, token = value.partition(" ")
        if scheme.lower() != "bearer":
            return None
        return self.cfg.authenticate(token.strip())

    async def handle(self, req):
        try:
            if req.path == "/healthz":
                return 200, b"ok\n", "text/plain"
            if self.authenticate(req) is None:
                return 401, error_body("token", "a route token is required"), "application/json"
            body = await req.body.read(schema.MAX_BODY) if req.method == "POST" else b""
            return await self.dispatch(req, body)
        except schema.RequestRefused as exc:
            return 400, error_body(exc.code, exc.message), "application/json"
        except RouteError as exc:
            return exc.status, error_body(exc.code, exc.message), "application/json"
        except HttpError as exc:
            return exc.status, error_body("http", exc.message), "application/json"
        except Exception as exc:  # noqa: BLE001  (never let one request kill the service)
            self.route.log("server_error", path=req.path, error=f"{type(exc).__name__}: {exc}")
            return 500, error_body("internal", "internal route error"), "application/json"

    async def dispatch(self, req, body):
        method, path = req.method, req.path
        if method == "GET" and path == "/status":
            return 200, body_of(self.route.status()), "application/json"
        if method == "GET" and path == "/pubkey":
            signer = self.route.signer
            return 200, body_of({"public_key": signer.public_key.hex(), "key_id": signer.key_id,
                                 "algorithm": "ed25519"}), "application/json"
        if method == "POST" and path == "/generate":
            return 202, body_of(await self.route.generate(schema.parse("generate", body))), "application/json"
        if method == "POST" and path == "/build":
            return 202, body_of(await self.route.build(schema.parse("build", body))), "application/json"
        match = CHAIN_PATH.match(path)
        if match and method == "POST" and match.group(2):
            return 202, body_of(await self.route.revise(match.group(1), schema.parse("revise", body))), "application/json"
        if match and method == "GET" and not match.group(2):
            try:
                wait = float((parse_qs(req.query).get("wait") or ["0"])[0])
            except ValueError:
                wait = 0.0
            return 200, body_of(await self.route.wait(match.group(1), wait)), "application/json"
        match = ENV_PATH.match(path)
        if match and method == "GET":
            data = self.route.environment_file(match.group(1), match.group(2))
            ctype = "application/gzip" if match.group(2).endswith(".gz") else "application/json"
            return 200, data, ctype
        return 404, error_body("not_found", "no such route path"), "application/json"
