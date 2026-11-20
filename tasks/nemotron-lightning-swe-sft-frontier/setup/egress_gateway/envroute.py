"""/envroute/...: Work's only way to the environment route (WP-v3-4 of V3_PLAN.md, decision 8).

The route is an operator service outside Work (``setup/env_route``). The
gateway forwards a fixed set of requests of the Work token to it, with the
route's own token (``[envroute] token_file``) instead of Work's:

    GET  /envroute/status                          GET  /envroute/pubkey
    POST /envroute/generate                        POST /envroute/build
    POST /envroute/chains/<chain>/revise           GET  /envroute/chains/<chain>?wait=S
    GET  /envroute/environments/<env>/task.tar.gz | report.json | receipt.json

A POST body must be one JSON object with exactly the keys of its request
(generate: parent and direction; revise: direction; build: receipt, and
optionally task), every value a string of its pattern, at most 4096 bytes;
the gateway forwards its canonical re-encoding, so no free text and no
formatting of Work's reaches the route (the route checks the same rules
again, ``setup/env_route/schema.py``). ``wait`` is the only query parameter
forwarded (0 to 50 seconds). Answers come back as the route sent them, at
most 1 GiB, and every request is logged (``logs/envroute.jsonl``: method,
path, status, bytes; never a body). The route takes no rollouts: no path
carries one.
"""
from __future__ import annotations

import json
import re
from urllib.parse import parse_qs

from .wire import Headers, HttpError, ResponseWriter

MAX_BODY = 4096
MAX_ANSWER = 1 << 30
CHAIN = r"chn-[0-9]{10}-[0-9a-f]{12}"
ENV = r"env-[0-9]{10}-[0-9a-f]{12}"
GETS = [re.compile(p) for p in (r"^status$", r"^pubkey$", rf"^chains/{CHAIN}$",
                                rf"^environments/{ENV}/(?:task\.tar\.gz|report\.json|receipt\.json)$")]
POSTS = {"generate": "generate", "build": "build"}
REVISE = re.compile(rf"^chains/{CHAIN}/revise$")
REQUESTS = {"generate": ({"parent", "direction"}, set()), "revise": ({"direction"}, set()),
            "build": ({"receipt"}, {"task"})}
PATTERNS = {"parent": re.compile(rf"^{ENV}$"), "direction": re.compile(r"^(?:harder|simpler)$"),
            "receipt": re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{7,127}$"),
            "task": re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")}


def envroute_error(status, message, code):
    return HttpError(status, message, body=json.dumps({"error": {"code": code, "message": message}}).encode(), code=code)


def _pairs(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise ValueError("duplicate key")
        out[key] = value
    return out


def checked_body(kind, raw):
    """The canonical bytes of a request of this kind, or HttpError 400."""
    try:
        obj = json.loads(raw.decode("utf-8"), object_pairs_hook=_pairs)
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise envroute_error(400, "the request body is one UTF-8 JSON object", "body_json") from None
    required, optional = REQUESTS[kind]
    if not isinstance(obj, dict) or not required <= set(obj) or set(obj) - required - optional:
        raise envroute_error(400, f"a {kind} request has exactly the keys {sorted(required | optional)}", "fields")
    for key, value in obj.items():
        if not isinstance(value, str) or not PATTERNS[key].fullmatch(value):
            raise envroute_error(400, f"{key} has the wrong form", key)
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


class EnvRoute:
    def __init__(self, gw):
        self.gw = gw
        self.cfg = gw.config

    def target(self, method, rest):
        path, _, query = rest.partition("?")
        kind = None
        if method == "GET" and any(p.fullmatch(path) for p in GETS):
            pass
        elif method == "POST" and path in POSTS:
            kind = POSTS[path]
        elif method == "POST" and REVISE.fullmatch(path):
            kind = "revise"
        else:
            raise envroute_error(404, "no such environment route path", "not_found")
        forwarded = ""
        if path.startswith("chains/") and method == "GET":
            try:
                wait = float((parse_qs(query).get("wait") or ["0"])[0])
            except ValueError:
                raise envroute_error(400, "wait is a number of seconds", "wait") from None
            if not 0 <= wait <= 50:
                raise envroute_error(400, "wait is 0 to 50 seconds", "wait")
            forwarded = f"?wait={wait:g}"
        return path, forwarded, kind

    async def handle(self, req, ctx, rest):
        if not self.cfg.envroute_enabled:
            raise envroute_error(503, "the environment route is not enabled on this gateway", "envroute_off")
        path, query, kind = self.target(req.method, rest)
        body = b""
        if kind is not None:
            raw = await req.body.read(MAX_BODY)
            body = checked_body(kind, raw)
        elif req.body.mode != "none":
            await req.body.drain()
        headers = Headers([("Authorization", "Bearer " + self.cfg.envroute_token), ("User-Agent", "d153-egress/1"),
                           ("Accept", "application/json, application/gzip")])
        if body:
            headers.set("Content-Type", "application/json")
        url = self.cfg.envroute_upstream + "/" + path + query
        try:
            resp = await self.gw.upstream.request(req.method, url, headers, body if req.method == "POST" else None,
                                                  timeout=self.cfg.envroute_timeout)
        except (ConnectionError, OSError, TimeoutError) as exc:
            raise envroute_error(502, "the environment route is unreachable", "envroute_unreachable") from exc
        ctx.label = path.split("/", 1)[0]
        try:
            ctype = resp.headers.get("content-type") or "application/json"
            out = ResponseWriter(req.writer, version=req.version)
            length = resp.headers.get("content-length")
            size = int(length) if length and length.isdigit() else None
            if size is not None and size > MAX_ANSWER:
                raise envroute_error(502, "the route's answer is too large", "envroute_answer")
            ctx.response = out
            await out.start(resp.status, Headers([("Content-Type", ctype)]), length=size)
            sent = 0
            async for chunk in resp.chunks():
                sent += len(chunk)
                if sent > MAX_ANSWER:
                    raise ConnectionError("the route's answer is too large")
                await out.write(chunk)
            await out.finish()
            ctx.status = resp.status
        finally:
            resp.close()
        self.gw.state.log("envroute", method=req.method, path=path, status=resp.status, sent=ctx.response.sent,
                          token=ctx.token_name)
        return req.keep_alive
