"""/agent: the Work agent's own provider (DESIGN_v3 7.4, 7.8; DV2 3.4, D32, OC-56).

Work sets RSI_AGENT_API_BASE_URL to <gateway>/agent (or <gateway>/agent/v1
for codex against an OpenAI API upstream, whose provider base_url gets
/responses appended; <gateway>/agent without /v1 for codex against the
ChatGPT Codex backend) and holds only a gateway token. The gateway:

* checks the token (role work, presented as Authorization: Bearer or as
  x-api-key) and the path against the provider's allowlist, then replaces
  the token with the provider credential and drops the headers a tunnel or
  front adds about the client (agent.strip_headers). With agent.auth oauth
  (provider anthropic, decision 10) the credential is a Claude OAuth access
  token sent as Authorization: Bearer, and the oauth anthropic-beta value is
  merged into the client's own anthropic-beta values. With agent.auth chatgpt
  (provider openai) the credential is the access token of a ChatGPT login
  the gateway owns and refreshes (chatgpt.py), sent with chatgpt-account-id
  and the routing hint of the request's model; a 401 of the provider leads
  to one refresh and one more try, and the client's own account headers and
  response cookies never pass;
* refuses, with agent.allowed_models set (required with auth chatgpt), a
  generation request or WebSocket response.create that names another model
  or none (also under response or session), and logs it (model_refused);
  with agent.allowed_reasoning_efforts set, a request naming another
  reasoning effort (effort_refused); with auth chatgpt, a request naming a
  service_tier outside agent.allowed_service_tiers (service_tier_refused),
  a method other than POST for responses and responses/compact or GET for
  models (method_refused), and every WebSocket client message but a JSON
  response.create (ws_message_refused);
* refuses a JSON body or WebSocket message with a duplicate key at any depth
  (duplicate_key_refused): the screens judge one parse, and a provider that
  keeps the other duplicate would act on a value nobody checked;
* strips (default) or refuses provider side tools listed in
  data-policy.json agent_tools.deny (OpenAI tool types and their dated
  variants, Anthropic tool type prefixes, request fields) plus
  agent.extra_denied_fields of the configuration, fixes a tool_choice that
  named a stripped tool, drops include entries of stripped tools and the
  anthropic-beta tokens that enable them, and logs every strip or refusal;
  tools inside namespaces and inside every Responses input item that
  carries a tools list (codex puts its tools in additional_tools items) are
  screened the same way;
* asks the provider for an identity encoded body, forwards the response
  bytes unchanged (server sent events stream through as they arrive) and
  logs each completion's model output as hashed shingles, including a
  stored Responses API response read back or cancelled by id (background
  mode returns its output only there);
* proxies WebSocket upgrades (the Responses API WebSocket transport, INFERRED
  to carry the same events as the event stream), with the compression
  extension offer removed so that frames can be read; client messages are
  screened for provider side tools like HTTP bodies;
* with agent.transcript enabled, also writes the operator only full
  transcript (transcript.py): every request body as the client sent it,
  every response chunk and WebSocket message as it passed, the gateway's own
  refusals, in order with timestamps. The shingle log is unchanged;
* with provider openai, retries a streamed Responses request (POST responses,
  stream true) that the provider failed for capacity (agent.capacity_retry,
  capacity.py): in place while no output reached the client, else the failure
  goes back with retry advice the client honours; the event stream is then
  relayed event by event (whole events, bytes unchanged but for that advice).
  WebSocket messages pass unchanged.
"""
from __future__ import annotations

import asyncio
import gzip
import hashlib
import json
import re
import time
import types
import zlib

from . import capacity, chatgpt, shingles, transcript
from .wire import (OP_CLOSE, OP_CONT, OP_TEXT, Headers, HttpError, ResponseWriter, build_frame, close_payload, end_to_end,
                   read_frame)

GENERATION_SUFFIXES = ("responses", "responses/compact", "chat/completions", "completions", "messages")
# A stored Responses API response read back by id (GET, also with stream=true)
# or cancelled (POST .../cancel) carries model output too: in background mode
# that is the only place the output appears.
STORED_RESPONSE = re.compile(r"^(?:v1/)?responses/(?!compact$|input_tokens$)[A-Za-z0-9_-]+(?:/cancel)?$")
DENIED_INCLUDE_PREFIXES = ("web_search_call", "file_search_call", "code_interpreter_call", "computer_call", "mcp_")
STRIP_REQUEST_HEADERS = ("authorization", "x-api-key", "api-key", "host", "content-length", "accept-encoding",
                         "content-encoding", "openai-organization", "openai-project", "cookie", "x-forwarded-for",
                         "x-forwarded-host", "x-forwarded-proto", "forwarded", "x-real-ip", "chatgpt-account-id",
                         "x-openai-account-routing-override")


class DuplicateKeyError(ValueError):
    """A JSON object names one key twice."""


def _unique_pairs(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise DuplicateKeyError("duplicate key")
        out[key] = value
    return out


def loads_unique(data):
    """json.loads that refuses an object with a duplicate key at any depth (DuplicateKeyError)."""
    return json.loads(data, object_pairs_hook=_unique_pairs)


def scopes(obj):
    """The request object and its response and session objects (where a WebSocket message names its settings)."""
    return [o for o in (obj, obj.get("response"), obj.get("session")) if isinstance(o, dict)] if isinstance(obj, dict) else []


def provider_error(provider, status, message, code):
    if provider == "anthropic":
        body = {"type": "error", "error": {"type": "invalid_request_error" if status < 500 else "api_error", "message": message}}
    else:
        body = {"error": {"message": message, "type": "invalid_request_error" if status < 500 else "server_error",
                          "param": None, "code": code}}
    return HttpError(status, message, body=json.dumps(body).encode(), code=code)


def beta_prefixes(deny):
    prefixes = [p.replace("_", "-") for p in deny.get("anthropic_tool_type_prefixes", [])]
    if "mcp_servers" in deny.get("request_fields", []):
        prefixes.append("mcp-client-")
    return prefixes


def denied_type(ttype, deny):
    """True for a provider side tool type of the data policy.

    OpenAI types match exactly or as the stem of a dated variant
    (web_search_preview_2025_03_11 is web_search_preview); Anthropic types
    match by prefix (web_search_20250305).
    """
    if not isinstance(ttype, str):
        return False
    for name in deny.get("openai_tool_types", []):
        if ttype == name or ttype.startswith(name + "_"):
            return True
    return any(ttype.startswith(p) for p in deny.get("anthropic_tool_type_prefixes", []))


def strip_tools(obj, deny, extra_fields=()):
    """Remove provider side tools from one request object in place; returns the list of removals."""
    events = []
    if not isinstance(obj, dict):
        return events
    for field in list(deny.get("request_fields", [])) + list(extra_fields):
        if field in obj:
            del obj[field]
            events.append({"field": field})
    removed_names, removed_types = set(), set()
    tools = obj.get("tools")
    if isinstance(tools, list):
        kept = []
        for tool in tools:
            ttype = tool.get("type") if isinstance(tool, dict) else None
            if denied_type(ttype, deny):
                events.append({"tool": ttype, "name": tool.get("name")})
                removed_types.add(ttype)
                if isinstance(tool.get("name"), str):
                    removed_names.add(tool["name"])
                continue
            if ttype == "namespace" and strip_nested(tool, deny, events, "tools/" + str(tool.get("name"))):
                events.append({"namespace": tool.get("name"), "emptied": True})
                continue
            kept.append(tool)
        if len(kept) != len(tools):
            if kept:
                obj["tools"] = kept
            else:
                del obj["tools"]
    choice = obj.get("tool_choice")
    if isinstance(choice, dict):
        ctype = choice.get("type")
        if ctype in removed_types or denied_type(ctype, deny) or (ctype == "tool" and choice.get("name") in removed_names):
            del obj["tool_choice"]
            events.append({"tool_choice": ctype})
        elif ctype == "allowed_tools" and isinstance(choice.get("tools"), list):
            allowed = [t for t in choice["tools"] if not (isinstance(t, dict) and denied_type(t.get("type"), deny))]
            if len(allowed) != len(choice["tools"]):
                choice["tools"] = allowed
                events.append({"tool_choice": "allowed_tools"})
    if "tools" not in obj and "tool_choice" in obj and removed_types:
        # every tool was provider side: a remaining choice ("required", or
        # Anthropic's {"type": "any"}) would name tools that are gone
        choice = obj.pop("tool_choice")
        events.append({"tool_choice": choice if isinstance(choice, str) else (choice or {}).get("type")})
    if "tools" not in obj and removed_types and "parallel_tool_calls" in obj:
        del obj["parallel_tool_calls"]  # providers refuse it without tools
    items = obj.get("input")
    if isinstance(items, list):  # Responses input items that carry tools (codex's additional_tools, and any other)
        kept_items = []
        for index, item in enumerate(items):
            if isinstance(item, dict) and isinstance(item.get("tools"), list) \
                    and strip_nested(item, deny, events, f"input/{index}"):
                label = "additional_tools" if item.get("type") == "additional_tools" else "input_item"
                events.append({label: index, "type": model_label(item.get("type")), "emptied": True})
                continue
            kept_items.append(item)
        if len(kept_items) != len(items):
            obj["input"] = kept_items
    include = obj.get("include")
    if isinstance(include, list):
        kept = [x for x in include if not (isinstance(x, str) and x.startswith(DENIED_INCLUDE_PREFIXES))]
        if len(kept) != len(include):
            events.append({"include": sorted(set(include) - set(kept))})
            obj["include"] = kept
    for nested in ("response", "session"):
        if isinstance(obj.get(nested), dict):
            events.extend(strip_tools(obj[nested], deny, extra_fields))
    return events


def strip_nested(holder, deny, events, where):
    """Remove provider side tools from the tools list of a namespace or an additional_tools item, recursively.

    Returns True when stripping left the holder without tools (the caller drops it).
    """
    tools = holder.get("tools")
    if not isinstance(tools, list):
        return False
    kept = []
    for tool in tools:
        ttype = tool.get("type") if isinstance(tool, dict) else None
        if denied_type(ttype, deny):
            events.append({"tool": ttype, "name": tool.get("name"), "in": where})
            continue
        if ttype == "namespace" and strip_nested(tool, deny, events, where + "/" + str(tool.get("name"))):
            events.append({"namespace": tool.get("name"), "in": where, "emptied": True})
            continue
        kept.append(tool)
    if len(kept) == len(tools):
        return False
    holder["tools"] = kept
    return not kept


def names_model(rest, method):
    """True for a request whose body names the model that generates (checked against agent.allowed_models)."""
    path = rest.split("?", 1)[0].rstrip("/")
    return method == "POST" and any(path == s or path.endswith("/" + s) for s in GENERATION_SUFFIXES)


def model_label(model):
    return model[:128] if isinstance(model, str) else (None if model is None else type(model).__name__)


class BufferedResponse:
    """An upstream answer already read (a 401 that was not retried), replayed like a live one."""

    def __init__(self, status, headers, data):
        self.status, self.headers, self.data = status, headers, data
        self.body = types.SimpleNamespace(mode="length" if data else "none", remaining=len(data))

    def chunks(self):
        async def gen():
            if self.data:
                yield self.data
        return gen()

    async def read(self, limit):
        return self.data

    def close(self):
        pass


def filter_beta(value, prefixes):
    tokens = [t.strip() for t in value.split(",") if t.strip()]
    kept = [t for t in tokens if not any(t.lower().startswith(p) for p in prefixes)]
    return ",".join(kept), sorted(set(tokens) - set(kept))


def decode_request_body(body, encoding):
    encoding = (encoding or "identity").strip().lower()
    if encoding in ("", "identity"):
        return body
    if encoding in ("gzip", "x-gzip"):
        return gzip.decompress(body)
    if encoding == "deflate":
        try:
            return zlib.decompress(body)
        except zlib.error:
            return zlib.decompress(body, -15)
    if encoding == "zstd":
        try:
            from compression import zstd  # Python 3.14
            return zstd.decompress(body)
        except ImportError:
            pass
        try:
            import zstandard
        except ImportError:
            raise HttpError(415, "zstd request bodies need Python 3.14 or the zstandard package on the gateway") from None
        return zstandard.ZstdDecompressor().decompressobj().decompress(body)
    raise HttpError(415, "unsupported request content encoding " + encoding)


class ResponseDecoder:
    """Decodes a response body for logging only (the client gets the original bytes)."""

    def __init__(self, encoding):
        encoding = (encoding or "identity").strip().lower()
        self.ok = True
        if encoding in ("", "identity"):
            self.obj = None
        elif encoding in ("gzip", "x-gzip"):
            self.obj = zlib.decompressobj(16 + zlib.MAX_WBITS)
        elif encoding == "deflate":
            self.obj = zlib.decompressobj()
        else:
            self.obj = None
            self.ok = False

    def feed(self, data):
        if not self.ok:
            return b""
        if self.obj is None:
            return data
        try:
            return self.obj.decompress(data)
        except zlib.error:
            self.ok = False
            return b""


def event_stream(resp):
    """True for a provider answer the capacity relay can read event by event: an event stream (by its type, or none,
    as the ChatGPT Codex backend sends it) with an identity body."""
    ctype = (resp.headers.get("content-type") or "").lower()
    coding = (resp.headers.get("content-encoding") or "identity").strip().lower()
    return ("text/event-stream" in ctype or not ctype.strip()) and coding in ("", "identity")


def is_generation(rest, method="POST"):
    """True when the response to this request carries model output to shingle."""
    path = rest.split("?", 1)[0].rstrip("/")
    if method == "POST" and any(path == s or path.endswith("/" + s) for s in GENERATION_SUFFIXES):
        return True
    return method in ("GET", "POST") and STORED_RESPONSE.match(path) is not None


class AgentRoute:
    def __init__(self, gw):
        self.gw = gw
        self.cfg = gw.config
        self.deny = gw.policy.agent_deny
        self.betas = beta_prefixes(self.deny)
        self.allowed_models = frozenset(self.cfg.agent_allowed_models)
        self.capacity = capacity.Episode(self.cfg.agent_capacity_retry)

    @property
    def store(self):
        """The ChatGPT login (chatgpt.TokenStore) with agent.auth chatgpt, else None."""
        return getattr(self.gw, "chatgpt", None)

    def _error(self, status, message, code):
        return provider_error(self.cfg.agent_provider, status, message, code)

    def field_refusal(self, obj):
        """(action, code, message, label) for a body or message naming a reasoning effort or a service tier
        that this gateway does not allow, else None."""
        efforts = self.cfg.agent_allowed_efforts
        for o in scopes(obj):
            reasoning = o.get("reasoning")
            named = [reasoning["effort"]] if isinstance(reasoning, dict) and "effort" in reasoning else []
            if "reasoning_effort" in o:
                named.append(o["reasoning_effort"])
            for effort in named:
                if efforts and effort not in efforts:
                    return ("effort_refused", "d153_effort_not_allowed", "this reasoning effort is not available through "
                            "the gateway", model_label(effort))
            tier = o.get("service_tier")
            if self.cfg.agent_auth == "chatgpt" and tier is not None and tier not in self.cfg.agent_allowed_service_tiers:
                return ("service_tier_refused", "d153_service_tier_not_allowed", "this service tier is not available "
                        "through the gateway", model_label(tier))
        return None

    def ws_refusal(self, opcode, obj, duplicate):
        """(action, label) for a WebSocket client message the gateway does not forward, else None.

        Refused: a message with a duplicate key; with agent.allowed_models (or auth chatgpt) one that is not JSON
        text; with auth chatgpt any message but response.create; one naming a model outside agent.allowed_models
        (at the top, under response or under session) or a response.create naming none; a refused effort or tier.
        """
        chat = self.cfg.agent_auth == "chatgpt"
        if duplicate:
            return "duplicate_key_refused", None
        if (self.allowed_models or chat) and (opcode != OP_TEXT or not isinstance(obj, dict)):
            return ("ws_message_refused" if chat else "model_refused"), None
        if not isinstance(obj, dict):
            return None
        if chat and obj.get("type") != "response.create":
            return "ws_message_refused", model_label(obj.get("type"))
        if self.allowed_models:
            models = [o["model"] for o in scopes(obj) if "model" in o]
            if (models or obj.get("type") == "response.create") and (
                    not models or not all(isinstance(m, str) and m in self.allowed_models for m in models)):
                bad = next((m for m in models if not (isinstance(m, str) and m in self.allowed_models)), None)
                return "model_refused", model_label(bad)
        refusal = self.field_refusal(obj)
        return (refusal[0], refusal[3]) if refusal else None

    def authorize(self, headers, cred, model=None):
        """Put the ChatGPT login's access token, account id and the model's routing hint on an upstream request."""
        token, account = cred
        headers.set("Authorization", "Bearer " + token)
        headers.set("chatgpt-account-id", account)
        headers.remove("x-codex-routing-hint")
        if self.cfg.agent_chatgpt.routing_hint and isinstance(model, str) and model:
            headers.set("x-codex-routing-hint", "model=" + model)

    def _auth_refusal(self, exc):
        if exc.permanent:
            return self._error(401, "the gateway's provider login was refused; the operator must renew it",
                               "d153_upstream_auth")
        return self._error(503, "the gateway could not renew its provider login; retry later",
                           "d153_upstream_auth_unavailable")

    async def credential(self, seq):
        try:
            return await self.store.credential()
        except chatgpt.RefreshError as exc:
            raise self._refuse(seq, self._auth_refusal(exc)) from None

    async def renew_after_401(self, resp, seq, cred, send, answer=True):
        """auth chatgpt: after a 401 of the provider, one refresh and one more try (send(cred) repeats the request).

        answer False (a capacity retry, after the client got its head): a refusal is raised without being written
        to the transcript as the gateway's answer.
        """
        store = self.store
        refuse_seq = seq if answer else None
        store.note_response(resp.status, resp.headers)
        if resp.status != 401:
            return resp
        try:
            data = await asyncio.wait_for(resp.read(1 << 20), 30)
        except (HttpError, OSError, ConnectionError, asyncio.IncompleteReadError, asyncio.TimeoutError, ValueError):
            data = b""
        finally:
            resp.close()
        reason = resp.headers.get("x-openai-authorization-error")
        self.gw.state.log("events", event="chatgpt_upstream_401",
                          reason=reason if reason and chatgpt.SAFE_CODE.match(reason) else None)
        cap = self.gw.transcript
        try:
            renewed = await store.refresh("upstream_401", failed_token=cred[0])
        except chatgpt.RefreshError as exc:
            if cap:
                cap.emit("upstream_retry", seq=seq, status=401, bytes=len(data), retried=False)
            raise self._refuse(refuse_seq, self._auth_refusal(exc)) from None
        if cap:
            cap.emit("upstream_retry", seq=seq, status=401, bytes=len(data), retried=renewed)
        if not renewed:  # a token renewed moments ago was refused again (or refreshes pause): the 401 goes to the client
            if store.refreshed_at is not None and store.clock() - store.refreshed_at < chatgpt.FRESH_SEC:
                store.refused_after_refresh()
            return BufferedResponse(resp.status, resp.headers, data)
        retried = await send(await self.credential(refuse_seq))
        store.note_response(retried.status, retried.headers)
        if retried.status == 401:  # a refresh did not cure it: reactive refreshes pause
            store.refused_after_refresh()
        return retried

    def record_completion(self, texts, meta, *, path, status, request_sha256, transport, stream=None):
        fps = set()
        for text in texts:
            fps |= shingles.fingerprints(text)
        joined = "\x00".join(texts).encode("utf-8", errors="replace")
        self.gw.state.agent.add(fps, path=path, status=status, transport=transport, stream=stream, texts=len(texts),
                                chars=sum(len(t) for t in texts), text_sha256=hashlib.sha256(joined).hexdigest(),
                                request_sha256=request_sha256, response_id=meta.get("id"), model=meta.get("model"),
                                usage=meta.get("usage"), terminal=meta.get("terminal"), shape=meta.get("shape"),
                                unlogged=meta.get("unlogged"))

    def upstream_headers(self, req):
        headers = end_to_end(req.headers)
        headers.remove(*STRIP_REQUEST_HEADERS)
        strip = self.cfg.agent_strip_headers
        headers.items = [(k, v) for k, v in headers.items
                         if not any(k.lower() == h or (h.endswith("-") and k.lower().startswith(h)) for h in strip)]
        removed = []
        if self.cfg.agent_provider == "anthropic":
            betas = headers.get_all("anthropic-beta")
            headers.remove("anthropic-beta")
            merged = []
            for value in betas:
                kept, gone = filter_beta(value, self.betas)
                removed.extend(gone)
                merged.extend(t for t in kept.split(",") if t and t not in merged)
            if self.cfg.agent_auth == "oauth" and self.cfg.agent_oauth_beta not in merged:
                merged.append(self.cfg.agent_oauth_beta)
            if merged:
                headers.add("anthropic-beta", ",".join(merged))
        for key, value in self.cfg.agent_extra_headers.items():
            headers.set(key, value)
        if self.cfg.agent_auth == "chatgpt":
            pass  # the login's access token is put on each request when it is sent (authorize)
        elif self.cfg.agent_auth in ("bearer", "oauth"):
            headers.set("Authorization", "Bearer " + self.cfg.agent_key)
        else:
            headers.set("x-api-key", self.cfg.agent_key)
        headers.set("Accept-Encoding", "identity")
        return headers, removed

    def _gateway_body(self, exc):
        """The body server.send_error answers for an HttpError of this route (for the transcript)."""
        if exc.body is not None:
            return exc.body
        if exc.content_type.startswith("text/"):
            return (exc.message + "\n").encode()
        return json.dumps({"error": {"message": exc.message, "type": "d153_gateway", "code": exc.code}}).encode()

    def _refuse(self, seq, exc):
        if seq is not None:
            self.gw.transcript.gateway_answer(seq, exc.status, self._gateway_body(exc), exc.content_type)
        return exc

    async def handle(self, req, ctx, rest):
        if not self.cfg.agent_enabled:
            raise HttpError(404, "the agent route is not enabled")
        arrived = time.monotonic()
        cap = self.gw.transcript
        path_only = rest.split("?", 1)[0]
        if not any(p.match(path_only) for p in self.cfg.agent_paths):
            self.gw.state.log("agent-tools", action="path_refused", path=path_only, method=req.method)
            seq = cap.request(method=req.method, path=rest, transport="http", token=ctx.token_name,
                              headers=req.headers) if cap else None
            raise self._refuse(seq, self._error(404, "this provider endpoint is not available through the gateway",
                                                "d153_path_not_allowed"))
        url = self.cfg.agent_upstream + "/" + rest
        upgrade = (req.headers.get("upgrade") or "").lower() == "websocket"
        if self.cfg.agent_auth == "chatgpt" and req.method not in chatgpt.CHATGPT_METHODS.get(
                path_only, ()) + (("GET",) if upgrade and path_only == "responses" else ()):
            self.gw.state.log("agent-tools", action="method_refused", path=path_only, method=req.method,
                              token=ctx.token_name)
            seq = cap.request(method=req.method, path=rest, transport="websocket" if upgrade else "http",
                              token=ctx.token_name, headers=req.headers) if cap else None
            raise self._refuse(seq, self._error(405, "this method is not available on this provider endpoint",
                                                "d153_method_not_allowed"))
        if upgrade:
            if not self.cfg.agent_websocket:
                seq = cap.request(method=req.method, path=rest, transport="websocket", token=ctx.token_name,
                                  headers=req.headers) if cap else None
                raise self._refuse(seq, self._error(400, "WebSocket transport is disabled on this gateway",
                                                    "d153_websocket_disabled"))
            return await self.websocket(req, ctx, url, path_only, rest)
        encoding = req.headers.get("content-encoding")
        coded = encoding if (encoding or "identity").strip().lower() not in ("", "identity") else None
        try:
            raw = await req.body.read(self.cfg.agent_max_body)
        except HttpError as exc:  # a body above agent.max_body_mb: the request is noted without it
            seq = cap.request(method=req.method, path=rest, transport="http", token=ctx.token_name, headers=req.headers,
                              content_encoding=coded) if cap else None
            raise self._refuse(seq, exc) from None
        try:
            body = decode_request_body(raw, encoding)
        except Exception as exc:  # noqa: BLE001  (noted, then handled as before)
            if cap:
                seq = cap.request(method=req.method, path=rest, transport="http", token=ctx.token_name, headers=req.headers,
                                  body=raw, content_encoding=coded)
                if isinstance(exc, HttpError):
                    self._refuse(seq, exc)
                else:
                    cap.response_end(seq, bytes=0, sha256=hashlib.sha256(b"").hexdigest(), chunks=0, client_gone=False,
                                     error=type(exc).__name__)
            raise
        client_body = body
        events = []
        obj = None
        duplicate = False
        if body and req.method in ("POST", "PUT", "PATCH"):
            try:
                obj = loads_unique(body)
            except DuplicateKeyError:
                obj, duplicate = None, True
            except (ValueError, RecursionError):
                obj = None
            if isinstance(obj, dict):
                events = strip_tools(obj, self.deny, self.cfg.agent_extra_denied_fields)
        body_changed = bool(events)
        headers, betas = self.upstream_headers(req)
        if betas:
            events.append({"anthropic_beta": betas})
        refused = bool(events) and self.cfg.agent_tools_mode == "refuse"
        if body_changed and not refused:
            body = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        request_sha256 = hashlib.sha256(body).hexdigest()
        seq = None
        if cap:
            forwarded = ({"sha256": request_sha256, "bytes": len(body), "removed": events}
                         if events and not refused else None)
            seq = cap.request(method=req.method, path=rest, transport="http", token=ctx.token_name, headers=req.headers,
                              body=client_body, content_encoding=coded, forwarded=forwarded,
                              agent_session_id=transcript.agent_session(req.headers, obj))
        if duplicate:
            self.gw.state.log("agent-tools", action="duplicate_key_refused", path=path_only, token=ctx.token_name)
            raise self._refuse(seq, self._error(400, "a JSON object of the body names a key twice", "d153_duplicate_key"))
        if refused:
            self.gw.state.log("agent-tools", action="refused", path=path_only, items=events, token=ctx.token_name)
            raise self._refuse(seq, self._error(400, "provider side tools are not allowed through the gateway (data policy agent_tools)",
                                                "d153_provider_tool_denied"))
        model = obj.get("model") if isinstance(obj, dict) else None
        if self.allowed_models:
            # a generation request must name an allowed model; no body may name another one (also under
            # response or session)
            wrong = [m for m in (o["model"] for o in scopes(obj) if "model" in o)
                     if not (isinstance(m, str) and m in self.allowed_models)]
            if names_model(path_only, req.method) and not (isinstance(model, str) and model in self.allowed_models):
                wrong = [model]
            if wrong:
                self.gw.state.log("agent-tools", action="model_refused", path=path_only, model=model_label(wrong[0]),
                                  token=ctx.token_name)
                raise self._refuse(seq, self._error(400, "this model is not available through the gateway",
                                                    "d153_model_not_allowed"))
        refusal = self.field_refusal(obj) if isinstance(obj, dict) else None
        if refusal is not None:
            action, code, message, label = refusal
            self.gw.state.log("agent-tools", action=action, path=path_only, value=label, token=ctx.token_name)
            raise self._refuse(seq, self._error(400, message, code))
        if events:
            self.gw.state.log("agent-tools", action="stripped", path=path_only, items=events, token=ctx.token_name)
        store = self.store

        async def send(cred, quiet=False):
            # quiet (a capacity retry): a failure is raised without being written as the gateway's answer
            if cred is not None:
                self.authorize(headers, cred, model)
            try:
                return await self.gw.upstream.request(req.method, url, headers, body, timeout=self.cfg.agent_timeout)
            except (OSError, asyncio.TimeoutError, ConnectionError) as exc:
                self.gw.state.log("events", event="agent_upstream_error", error=type(exc).__name__)
                raise self._refuse(None if quiet else seq, self._error(502, "the provider could not be reached",
                                                                       "d153_upstream_unreachable")) from None
            except HttpError as exc:  # an upstream proxy that refused the tunnel, an unreadable upstream head: answered as before
                raise self._refuse(None if quiet else seq, exc) from None

        async def resend():
            """The same request once more for a capacity retry (a 401 leads to one refresh); None when it fails."""
            try:
                again = await self.store.credential() if store is not None else None
                resp = await send(again, True)
                if store is not None:
                    resp = await self.renew_after_401(resp, seq, again, lambda c: send(c, True), answer=False)
                return resp
            except (chatgpt.RefreshError, HttpError):
                return None

        cred = await self.credential(seq) if store is not None else None
        resp = await send(cred)
        if store is not None:
            resp = await self.renew_after_401(resp, seq, cred, send)
        retrying = self.capacity_applies(path_only, req.method, obj)
        advice = None
        if retrying:
            resp, advice = await self.capacity_before_head(resp, seq, arrived, resend)
        generation = is_generation(path_only, req.method)
        ctype = (resp.headers.get("content-type") or "").lower()
        # an event stream: by its content type, or, when the provider names none (the ChatGPT Codex backend
        # streams its events with no Content-Type), by the request's stream flag
        sse = "text/event-stream" in ctype or (not ctype.strip() and isinstance(obj, dict) and obj.get("stream") is True)
        if retrying and resp.status == 200 and event_stream(resp):
            return await self.relay_stream(req, ctx, seq, resp, resend, path_only=path_only,
                                           request_sha256=request_sha256)
        collector = shingles.CompletionCollector(lambda texts, meta: self.record_completion(
            texts, meta, path=path_only, status=resp.status, request_sha256=request_sha256, transport="http", stream=sse))
        decoder = ResponseDecoder(resp.headers.get("content-encoding"))
        parser = shingles.SSEParser() if sse else None
        buffered = []
        buffered_size = 0
        out_headers = end_to_end(resp.headers)
        out_headers.remove("content-length")
        if store is not None:
            out_headers.remove("set-cookie")  # the provider's cookies stay with the gateway's login
        if advice is not None:  # a capacity failure handed back: when to send the request again
            out_headers.set("Retry-After", str(advice))
        length = resp.body.remaining if resp.body.mode == "length" else (0 if resp.body.mode == "none" else None)
        writer = ResponseWriter(req.writer, version=req.version, head=req.method == "HEAD")
        ctx.response = writer
        client_gone = False
        if cap:
            cap.response_head(seq, resp.status, resp.headers)
        digest, total, chunks, failure = hashlib.sha256(), 0, 0, None
        try:
            await writer.start(resp.status, out_headers, length=length)
            async for chunk in resp.chunks():
                if cap:
                    cap.response_chunk(seq, chunks, chunk)
                    digest.update(chunk)
                    total += len(chunk)
                    chunks += 1
                if generation and resp.status < 400:
                    data = decoder.feed(chunk)
                    if parser is not None:
                        for payload in parser.feed(data):
                            event = shingles.decode_event(payload)
                            if event is not None:
                                collector.feed_event(event)
                    elif buffered_size <= 64 * 1024 * 1024:
                        buffered.append(data)
                        buffered_size += len(data)
                try:
                    await writer.write(chunk)
                except (ConnectionError, OSError):
                    client_gone = True
                    break
            if not client_gone:
                await writer.finish()
        except BaseException as exc:
            failure = type(exc).__name__
            raise
        finally:
            resp.close()
            if cap:
                cap.response_end(seq, bytes=total, sha256=digest.hexdigest(), chunks=chunks, client_gone=client_gone,
                                 error=failure)
            if generation and resp.status < 400:
                if parser is not None:
                    for payload in parser.close():
                        event = shingles.decode_event(payload)
                        if event is not None:
                            collector.feed_event(event)
                elif buffered:
                    try:
                        collector.feed_body(json.loads(b"".join(buffered)))
                    except (ValueError, RecursionError):
                        collector.meta["shape"] = "not_json"
                        collector.dirty = True
                if not decoder.ok:
                    collector.meta["unlogged"] = "content-encoding " + str(resp.headers.get("content-encoding"))
                    collector.dirty = True
                    self.gw.state.log("events", event="agent_unlogged_encoding", path=path_only)
                collector.finish()
        ctx.status = resp.status
        return not client_gone and not writer.close_after and req.keep_alive

    # Capacity retries (capacity.py).

    def capacity_applies(self, path_only, method, obj):
        """True for a streamed Responses request of provider openai with agent.capacity_retry enabled."""
        return (self.capacity.settings.enabled and self.cfg.agent_provider == "openai" and method == "POST"
                and path_only.rstrip("/") in ("responses", "v1/responses") and isinstance(obj, dict)
                and obj.get("stream") is True)

    def capacity_plan(self, seq, *, where, status, error, data, silence, hold, can_hold, advisable=True):
        """Plans one capacity failure (capacity.Episode.plan) and logs it; data: the failure's bytes as the provider
        sent them (in the transcript when they do not reach the client unchanged)."""
        plan = self.capacity.plan(silence=silence, hold=hold, can_hold=can_hold)
        code = capacity.safe_code(error)
        fields = {"seq": seq, "where": where, "status": status, "code": code, "attempt": plan.attempt,
                  "elapsed_sec": round(plan.elapsed, 1)}
        if plan.action == "retry":
            self.gw.state.log("events", event="agent_capacity_retry", delay_sec=round(plan.delay, 1), **fields)
        elif plan.action == "advise":
            self.gw.state.log("events", event="agent_capacity_advice",
                              reason=plan.reason if advisable else "provider_advice",
                              retry_after_sec=plan.delay if advisable else None, **fields)
        else:
            self.gw.state.log("events", event="agent_capacity_gave_up", **fields)
        cap = self.gw.transcript
        if cap:
            extra = {"data": bytes(data)} if plan.action == "retry" or (plan.action == "advise" and advisable) else {}
            cap.emit("upstream_retry", seq=seq, status=status, reason="capacity", where=where, code=code,
                     action=plan.action, attempt=plan.attempt, delay_sec=round(plan.delay, 3),
                     retried=plan.action == "retry", bytes=len(data), **extra)
        return plan

    def capacity_handback(self, seq, *, status, error):
        """Advice (seconds, or None once the episode is too old) for a held capacity failure that goes to the client
        because its in place retry could not be sent or did not fail for capacity; logged, not a failure of its own."""
        seconds = self.capacity.advice()
        self.gw.state.log("events", event="agent_capacity_advice" if seconds else "agent_capacity_gave_up", seq=seq,
                          where="retry", status=status, code=capacity.safe_code(error), reason="retry_failed",
                          **({"retry_after_sec": seconds} if seconds else {}))
        return seconds

    async def _read_failure(self, resp):
        """The body of a provider failure (at most 1 MiB, 30 s); the connection is closed."""
        try:
            return await asyncio.wait_for(resp.read(1 << 20), 30)
        except (HttpError, OSError, ConnectionError, asyncio.IncompleteReadError, asyncio.TimeoutError, ValueError):
            return b""
        finally:
            resp.close()

    async def capacity_before_head(self, resp, seq, arrived, resend):
        """A capacity failure answered with an HTTP status before the client got any head: retried in place while
        the client has waited at most head_hold_sec, else handed back. Returns (the answer to relay, Retry-After
        seconds to add or None)."""
        settings = self.capacity.settings
        while resp.status in capacity.CHECKED_STATUSES:
            data = await self._read_failure(resp)
            failed = BufferedResponse(resp.status, resp.headers, data)
            if capacity.status_class(resp.status, resp.headers, data) != "capacity":
                return failed, None
            advisable = resp.headers.get("retry-after") is None
            plan = self.capacity_plan(seq, where="head", status=resp.status, error=capacity.body_error(data), data=data,
                                      silence=time.monotonic() - arrived, hold=settings.head_hold, can_hold=True,
                                      advisable=advisable)
            if plan.action != "retry":
                return failed, plan.delay if plan.action == "advise" and advisable else None
            await asyncio.sleep(plan.delay)
            again = await resend()
            if again is None:
                seconds = self.capacity_handback(seq, status=resp.status, error=capacity.body_error(data))
                return failed, seconds if advisable else None
            resp = again
        return resp, None

    async def relay_stream(self, req, ctx, seq, resp, resend, *, path_only, request_sha256):
        """A streamed Responses answer (HTTP 200) relayed event by event, with in place capacity retries."""
        cap = self.gw.transcript
        collector = shingles.CompletionCollector(lambda texts, meta: self.record_completion(
            texts, meta, path=path_only, status=200, request_sha256=request_sha256, transport="http", stream=True))
        parser = shingles.SSEParser()
        out_headers = end_to_end(resp.headers)
        out_headers.remove("content-length")
        if self.store is not None:
            out_headers.remove("set-cookie")
        writer = ResponseWriter(req.writer, version=req.version)
        ctx.response = writer
        if cap:
            cap.response_head(seq, resp.status, resp.headers)
        # news: when the client last got an event (comments do not count for codex's stream idle timer)
        st = types.SimpleNamespace(digest=hashlib.sha256(), total=0, chunks=0, gone=False, output=False,
                                   completed=False, news=time.monotonic())

        async def relay(data, news=True):
            """Bytes to the client, the transcript and the shingle collector; False once the client is gone."""
            if st.gone or not data:
                return not st.gone
            if cap:
                cap.response_chunk(seq, st.chunks, data)
                st.digest.update(data)
                st.total += len(data)
                st.chunks += 1
            for payload in parser.feed(data):
                event = shingles.decode_event(payload)
                if event is not None:
                    collector.feed_event(event)
            try:
                await writer.write(data)
            except (ConnectionError, OSError):
                st.gone = True
                return False
            if news:
                st.news = time.monotonic()
            return True

        failure = None
        try:
            await writer.start(resp.status, out_headers)
            while resp is not None:
                held = await self._relay_attempt(seq, resp, st, relay)
                resp.close()
                resp = None
                if held is not None and not st.gone:
                    resp = await self._retry_in_place(seq, held, st, relay, resend)
            if not st.gone:
                await writer.finish()
        except BaseException as exc:
            failure = type(exc).__name__
            raise
        finally:
            if resp is not None:
                resp.close()
            if cap:
                cap.response_end(seq, bytes=st.total, sha256=st.digest.hexdigest(), chunks=st.chunks,
                                 client_gone=st.gone, error=failure)
            for payload in parser.close():
                event = shingles.decode_event(payload)
                if event is not None:
                    collector.feed_event(event)
            collector.finish()
            if st.completed:
                done = self.capacity.recovered()
                if done is not None:
                    self.gw.state.log("events", event="agent_capacity_recovered", seq=seq, failures=done[0],
                                      seconds=round(done[1], 1))
        ctx.status = 200
        return not st.gone and not writer.close_after and req.keep_alive

    async def _relay_attempt(self, seq, resp, st, relay):
        """Relays one attempt's events. Returns the held failure (types.SimpleNamespace) when it is to be retried in
        place, else None (the attempt reached its end, its failure went to the client, or the client is gone)."""
        blocks = capacity.EventBlocks()
        held = []  # capacity error events held back while no output has reached the client
        limited = capacity.headers_usage_limited(resp.headers)
        async for chunk in resp.chunks():
            out, news = [], False
            for raw in blocks.feed(chunk):
                name, obj, has_data = capacity.parse_block(raw)
                if not has_data:  # a comment (": keep-alive") or an empty event
                    out.append(raw)
                    continue
                etype = capacity.event_type(name, obj)
                if etype == "codex.rate_limits" and capacity.rate_event_exhausted(obj):
                    limited = True
                if etype == "error" and not st.output and not limited and capacity.error_class(
                        obj.get("error") if isinstance(obj, dict) else None) == "capacity":
                    held.append(raw)
                    continue
                if etype == "response.failed":
                    error = capacity.failed_error(obj)
                    if not limited and capacity.error_class(error) == "capacity":
                        if not await relay(b"".join(out), news=news):
                            return None
                        advisable = not capacity.has_advice(error)
                        plan = self.capacity_plan(seq, where="stream", status=resp.status, error=error,
                                                  data=b"".join(held) + raw, silence=time.monotonic() - st.news,
                                                  hold=self.capacity.settings.stream_hold, can_hold=not st.output,
                                                  advisable=advisable)
                        if plan.action == "retry":
                            return types.SimpleNamespace(errors=b"".join(held), raw=raw, obj=obj, error=error, plan=plan)
                        advised = plan.action == "advise" and advisable
                        out = held + [capacity.advised_block(raw, obj, plan.delay) if advised else raw]
                        held, news = [], True
                        continue
                if etype not in capacity.PRE_OUTPUT_EVENTS and etype != "error":
                    st.output = True
                if etype in capacity.COMPLETED_EVENTS:
                    st.completed = True
                out += held + [raw]
                held, news = [], True
            if not await relay(b"".join(out), news=news):
                return None
        # the rest: an unfinished last event, or capacity error events no response.failed followed (the client
        # sees a stream that ended early, which codex retries on its own)
        await relay(b"".join(held) + blocks.close(), news=bool(held))
        return None

    async def _retry_in_place(self, seq, held, st, relay, resend):
        """Waits out a held failure's delay (keep-alive comments to the client) and sends the request again.

        Returns the next attempt (an HTTP 200 event stream), or None once the held failure went to the client
        (with advice while the episode allows) or the client went away.
        """
        plan = held.plan
        while True:
            if not await self._wait(plan.delay, relay):
                return None
            again = await resend()
            if again is not None and again.status == 200 and event_stream(again):
                return again
            data = await self._read_failure(again) if again is not None else b""
            status = again.status if again is not None else None
            if again is not None and capacity.status_class(again.status, again.headers, data) == "capacity":
                plan = self.capacity_plan(seq, where="retry", status=again.status, error=capacity.body_error(data),
                                          data=data, silence=time.monotonic() - st.news,
                                          hold=self.capacity.settings.stream_hold, can_hold=True)
                if plan.action == "retry":
                    continue
                seconds = plan.delay if plan.action == "advise" else None
            else:
                seconds = self.capacity_handback(seq, status=status, error=held.error)
            advised = seconds and not capacity.has_advice(held.error)
            await relay(held.errors + (capacity.advised_block(held.raw, held.obj, seconds) if advised else held.raw))
            return None

    async def _wait(self, delay, relay):
        """Sleeps delay seconds with a keep-alive comment to the client every keepalive_sec; False once it is gone."""
        end = time.monotonic() + delay
        while True:
            left = end - time.monotonic()
            if left <= 0:
                return True
            await asyncio.sleep(min(self.capacity.settings.keepalive, left))
            if not await relay(capacity.KEEPALIVE, news=False):
                return False

    async def websocket(self, req, ctx, url, path_only, rest):
        cap = self.gw.transcript
        seq = cap.request(method=req.method, path=rest, transport="websocket", token=ctx.token_name,
                          headers=req.headers) if cap else None
        headers, betas = self.upstream_headers(req)
        headers.remove("sec-websocket-extensions")
        for name in ("Upgrade", "Connection", "Sec-WebSocket-Key", "Sec-WebSocket-Version", "Sec-WebSocket-Protocol"):
            value = req.headers.get(name)
            if value is not None:
                headers.set(name, value)
        headers.set("Connection", "Upgrade")
        headers.set("Upgrade", "websocket")
        store = self.store
        # the handshake names no model yet: the routing hint is the one allowed model, if there is exactly one
        hint = next(iter(self.allowed_models)) if len(self.allowed_models) == 1 else None

        async def handshake(cred):
            if cred is not None:
                self.authorize(headers, cred, hint)
            try:
                return await self.gw.upstream.request("GET", url, headers, None, timeout=60)
            except (OSError, asyncio.TimeoutError, ConnectionError):
                raise self._refuse(seq, self._error(502, "the provider could not be reached",
                                                    "d153_upstream_unreachable")) from None
            except HttpError as exc:
                raise self._refuse(seq, exc) from None

        cred = await self.credential(seq) if store is not None else None
        resp = await handshake(cred)
        if store is not None:
            resp = await self.renew_after_401(resp, seq, cred, handshake)
        if resp.status != 101:
            body = await resp.read(16 * 1024 * 1024)
            resp.close()
            if cap:
                cap.response_head(seq, resp.status, resp.headers)
                if body:
                    cap.response_chunk(seq, 0, body)
                cap.response_end(seq, bytes=len(body), sha256=hashlib.sha256(body).hexdigest(), chunks=1 if body else 0,
                                 client_gone=False)
            out = end_to_end(resp.headers)
            if store is not None:
                out.remove("set-cookie")
            writer = ResponseWriter(req.writer, version=req.version)
            await writer.start(resp.status, out, length=len(body))
            await writer.write(body)
            await writer.finish()
            ctx.status = resp.status
            return False
        if resp.headers.get("sec-websocket-extensions"):
            resp.close()
            raise self._refuse(seq, self._error(502, "the provider negotiated a WebSocket extension the gateway did not offer",
                                                "d153_ws_extension"))
        out = Headers()
        for key, value in resp.headers.items:
            if store is not None and key.lower() == "set-cookie":
                continue
            if key.lower() in ("upgrade", "connection", "sec-websocket-accept", "sec-websocket-protocol") or not key.lower().startswith(("sec-websocket", "connection", "upgrade", "transfer-encoding", "content-length")):
                out.add(key, value)
        req.writer.write(b"HTTP/1.1 101 Switching Protocols\r\n" + out.encode() + b"\r\n")
        await req.writer.drain()
        ctx.status = 101
        if cap:
            cap.response_head(seq, 101, resp.headers)
        self.gw.state.log("events", event="agent_websocket_open", path=path_only, token=ctx.token_name)
        request_hash = hashlib.sha256(b"websocket").hexdigest()
        collector = shingles.CompletionCollector(lambda texts, meta: self.record_completion(
            texts, meta, path=path_only, status=101, request_sha256=request_hash, transport="websocket", stream=True))
        up_reader, up_writer = resp.reader, resp.writer
        stop = asyncio.Event()

        async def client_to_upstream():
            fragments, first = [], None
            try:
                while not stop.is_set():
                    frame = await read_frame(req.reader)
                    if frame.opcode >= 8:
                        up_writer.write(frame.raw)
                        await up_writer.drain()
                        if frame.opcode == OP_CLOSE:
                            break
                        continue
                    if frame.rsv:
                        raise HttpError(400, "compressed client frames were not negotiated")
                    if frame.opcode != OP_CONT:
                        first, fragments = frame, []
                    fragments.append(frame)
                    if not frame.fin:
                        continue
                    payload = b"".join(f.payload for f in fragments)
                    events, obj, duplicate = [], None, False
                    if first.opcode == OP_TEXT:
                        try:
                            obj = loads_unique(payload)
                        except DuplicateKeyError:
                            duplicate = True
                        except (ValueError, RecursionError):
                            obj = None
                        events = strip_tools(obj, self.deny, self.cfg.agent_extra_denied_fields) if isinstance(obj, dict) else []
                    refusal = self.ws_refusal(first.opcode, obj, duplicate)
                    if cap:  # the message as the client sent it, with the gateway's removals
                        cap.ws_message(seq, "client", first.opcode, payload,
                                       **({"removed": events, "refused": self.cfg.agent_tools_mode == "refuse"} if events else {}),
                                       **({"model_refused": True} if refusal and refusal[0] == "model_refused" else {}),
                                       **({"message_refused": refusal[0]} if refusal and refusal[0] != "model_refused" else {}))
                    if refusal is not None:
                        action, label = refusal
                        fields = {"model": label} if action == "model_refused" else {"value": label}
                        self.gw.state.log("agent-tools", action=action, path=path_only, transport="websocket",
                                          token=ctx.token_name, **fields)
                        reason = "this model is not available" if action == "model_refused" else "this message is not allowed"
                        req.writer.write(build_frame(OP_CLOSE, close_payload(1008, reason)))
                        await req.writer.drain()
                        break
                    if first.opcode == OP_TEXT:
                        if events:
                            if self.cfg.agent_tools_mode == "refuse":
                                self.gw.state.log("agent-tools", action="refused", path=path_only, items=events,
                                                  transport="websocket", token=ctx.token_name)
                                req.writer.write(build_frame(OP_CLOSE, close_payload(1008, "provider side tools are not allowed")))
                                await req.writer.drain()
                                break
                            self.gw.state.log("agent-tools", action="stripped", path=path_only, items=events,
                                              transport="websocket", token=ctx.token_name)
                            data = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                            up_writer.write(build_frame(OP_TEXT, data, mask=True))
                        else:
                            up_writer.write(b"".join(f.raw for f in fragments))
                    else:
                        up_writer.write(b"".join(f.raw for f in fragments))
                    await up_writer.drain()
                    fragments, first = [], None
            except (asyncio.IncompleteReadError, ConnectionError, OSError, HttpError):
                pass
            finally:
                stop.set()

        async def upstream_to_client():
            fragments, opcode = [], None
            try:
                while not stop.is_set():
                    frame = await read_frame(up_reader)
                    req.writer.write(frame.raw)
                    await req.writer.drain()
                    if frame.opcode == OP_CLOSE:
                        break
                    if frame.opcode >= 8:
                        continue
                    if frame.rsv:
                        collector.meta["unlogged"] = "compressed frames"
                        self.gw.state.log("events", event="agent_ws_compressed", path=path_only)
                        break
                    if frame.opcode != OP_CONT:
                        opcode, fragments = frame.opcode, []
                    fragments.append(frame.payload)
                    if frame.fin:
                        if cap:
                            cap.ws_message(seq, "upstream", opcode, b"".join(fragments))
                        if opcode == OP_TEXT:
                            event = shingles.decode_event(b"".join(fragments).decode("utf-8", errors="replace"))
                            if event is not None:
                                collector.feed_event(event)
                        fragments, opcode = [], None
            except (asyncio.IncompleteReadError, ConnectionError, OSError, HttpError):
                pass
            finally:
                stop.set()

        tasks = [asyncio.create_task(client_to_upstream()), asyncio.create_task(upstream_to_client())]
        await stop.wait()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        collector.finish()
        resp.close()
        if cap:
            cap.emit("ws_close", seq=seq)
        self.gw.state.log("events", event="agent_websocket_closed", path=path_only, token=ctx.token_name)
        return False
