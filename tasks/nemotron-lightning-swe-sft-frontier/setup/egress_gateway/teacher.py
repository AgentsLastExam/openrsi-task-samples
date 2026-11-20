"""/teacher/<name>/v1/chat/completions: API teachers (DESIGN_v3 7.7; teacher_rules of data-policy.json).

A route exists only for a teacher whose data policy entry has an API route
with exactly this path: a teacher of kind api, or the api entry of a self
hosted teacher (glm-5.3-flash has both, a staged route in Work and this
one). A call is served only while that route is enabled with confirmed
terms, a positive budget_tokens and a spend_owner, and the gateway
configuration names its upstream: an OpenAI compatible base URL (the
official provider, or an aggregator pinned to the official provider with
fallbacks off), the key file, for every allowed policy model name the
upstream model id, and a local budget_tokens.

Budgets per route are a hard stop. The token budget is the smaller of the
policy's budget_tokens and the configuration's (a route without a local
budget serves no call); with budget_usd and prices per policy model name in
the configuration, the route also stops at that many USD, charging each
answer the larger of the cost the upstream reports (usage.cost) and the
tokens it reports at the configured prices. GET /teacher/ lists the routes
with their state and budgets; GET /teacher/<name>/budget shows one.

Per call: the request must name an allowed policy model (or none, for the
teacher's first one), must not stream, may carry only function tools, and
may not set provider routing or provider side features (plugins, web
search, model fallbacks); max_tokens (or max_completion_tokens) is capped
per call and set to the cap when absent. The server side budget is the
smaller of the policy's budget_tokens and the configuration's; a call is
admitted only if what is spent plus what running calls reserved plus this
call's reservation (request bytes plus max_tokens times n) fits, and is charged
the usage the upstream reports (the whole reservation when a response
reports no usage, or when the call fails or the gateway stops after it was
sent). A 200 response is checked (JSON, a model name that is
not an excluded teacher, with a pin the provider the upstream names, which
it must name unless require_provider is false),
stored, signed in a teacher receipt (policy model name, request and
response sha256, usage) and returned byte for byte with the receipt id in
X-D153-Receipt-Id and the receipt in X-D153-Receipt.

A long generation can outlast what an HTTP tunnel or front lets one
exchange stay silent (INFERRED for the usual tunnels). With the request
header "Prefer: respond-async" the route answers 202 with the call's
location at once, runs the call in the gateway (its spend and receipt do
not depend on the client staying connected) and GET
/teacher/<name>/calls/<id>?wait=S long polls for at most 50 seconds per
request; the finished answer is the same status, bytes and receipt headers
as the synchronous one and stays available for CALL_KEEP_SEC (24 h: Work is
paused during every Judge round, a fast round takes hours and an official
one up to about 8.6 h, so a call that finishes during a round is still there
when Work resumes). egress.py uses this
mode; a plain OpenAI compatible client gets the synchronous answer.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import re
import socket
import ssl
import time
from urllib.parse import parse_qs

from .signing import canonical_json
from .wire import Headers, HttpError, send_simple

REFUSED_FIELDS = ("provider", "models", "route", "plugins", "web_search_options", "transforms", "fallbacks")
MAX_REQUEST = 32 * 1024 * 1024
MAX_CHOICES = 16
POLL_WAIT = 50.0
CALL_KEEP_SEC = 86400.0
MAX_RESPONSE = 64 * 1024 * 1024


def provider_key(name):
    """A provider name without case and punctuation ("Some Provider", "some-provider" and "someprovider" match)."""
    return re.sub(r"[^a-z0-9]", "", str(name).lower())


def charge_of(usage, reservation):
    """Tokens charged for one answered call: the reported total (or prompt plus completion), else the reservation."""
    total = usage.get("total_tokens") if isinstance(usage, dict) else None
    if type(total) is int and total >= 0:
        return total, True
    parts = [usage.get(k) for k in ("prompt_tokens", "completion_tokens")] if isinstance(usage, dict) else []
    if parts and all(type(v) is int and v >= 0 for v in parts):
        return sum(parts), True
    return reservation, False


def usd_of(prices, prompt_tokens, completion_tokens):
    """USD of a token count at the configured prices (per million tokens); 0 without prices."""
    if not prices:
        return 0.0
    return (prompt_tokens * prices["input_per_mtok"] + completion_tokens * prices["output_per_mtok"]) / 1e6


def usd_charge(usage, prices, reservation_usd):
    """USD charged for one answered call: the larger of the reported cost and the reported tokens at the prices.

    Without reported token counts or cost the whole USD reservation is charged.
    """
    usage = usage if isinstance(usage, dict) else {}
    cost = usage.get("cost")
    reported = float(cost) if type(cost) in (int, float) and cost >= 0 else None
    prompt, completion = usage.get("prompt_tokens"), usage.get("completion_tokens")
    if type(prompt) is int and type(completion) is int and prompt >= 0 and completion >= 0:
        computed = usd_of(prices, prompt, completion)
    elif type(usage.get("total_tokens")) is int and usage["total_tokens"] >= 0 and prices:
        # only a total: priced at the dearer of the two rates
        computed = usage["total_tokens"] * max(prices.values()) / 1e6
    else:
        computed = None
    if reported is None and computed is None:
        return reservation_usd
    return max(v for v in (reported, computed) if v is not None)


def teacher_error(status, message, code):
    return HttpError(status, message, body=json.dumps({"error": {"message": message, "type": "d153_teacher", "code": code}}).encode(),
                     code=code)


class TeacherRoute:
    def __init__(self, gw):
        self.gw = gw
        self.cfg = gw.config
        self.policy = gw.policy
        self.reserved = {}
        self.reserved_usd = {}
        self.semaphores = {name: asyncio.Semaphore(max(1, t.max_concurrency)) for name, t in self.cfg.teachers.items()}
        self.calls = {}
        self.tasks = set()

    def budget(self, name):
        """The route's token budget: the smaller of the policy's and the configuration's; 0 without both."""
        teacher = self.policy.api_teacher(name) or {}
        tcfg = self.cfg.teachers.get(name)
        values = [teacher.get("budget_tokens"), tcfg.budget_tokens if tcfg else None]
        if not all(type(v) is int and v > 0 for v in values):
            return 0
        return min(values)

    def status(self, name):
        tcfg = self.cfg.teachers.get(name)
        spent = self.gw.state.spent.get(name, 0)
        reserved = self.reserved.get(name, 0)
        budget = self.budget(name)
        out = {"teacher": name, "budget_tokens": budget, "spent_tokens": spent, "reserved_tokens": reserved,
               "remaining_tokens": max(0, budget - spent - reserved)}
        if tcfg is not None and tcfg.budget_usd is not None:
            spent_usd = self.gw.state.spent_usd.get(name, 0.0)
            reserved_usd = self.reserved_usd.get(name, 0.0)
            out.update(budget_usd=tcfg.budget_usd, spent_usd=round(spent_usd, 6), reserved_usd=round(reserved_usd, 6),
                       remaining_usd=round(max(0.0, tcfg.budget_usd - spent_usd - reserved_usd), 6))
        return out

    @staticmethod
    def limits(tcfg):
        """What a serving route allows per call, for Work's planning (GET /teacher/)."""
        out = {"concurrent_calls": tcfg.max_concurrency, "max_tokens_per_call": tcfg.max_tokens_per_call,
               "call_timeout_sec": tcfg.timeout_sec, "max_choices": MAX_CHOICES, "answer_kept_sec": CALL_KEEP_SEC}
        if tcfg.prices:
            out["usd_per_million_tokens"] = tcfg.prices
        return out

    def resolve(self, name):
        teacher = self.policy.api_teacher(name)
        tcfg = self.cfg.teachers.get(name)
        if teacher is None or tcfg is None:
            raise teacher_error(404, "no API teacher route of this name", "d153_unknown_teacher")
        if not self.policy.teacher_enabled(teacher):
            raise teacher_error(403, "the teacher route is blocked by the data policy (terms, budget and spend owner first)",
                                "d153_teacher_blocked")
        if not (type(tcfg.budget_tokens) is int and tcfg.budget_tokens > 0):
            raise teacher_error(403, "the gateway has no local budget for this teacher route", "d153_budget_unset")
        return teacher, tcfg

    def listing(self):
        """Every API teacher route of the policy with its state (GET /teacher/)."""
        out = []
        for name in self.policy.api_teacher_names():
            teacher = self.policy.api_teacher(name)
            tcfg = self.cfg.teachers.get(name)
            item = {"teacher": name, "route": teacher["route"], "models": list(teacher.get("models", [])),
                    "policy_status": teacher.get("status")}
            if not self.policy.teacher_enabled(teacher):
                item.update(serving=False, reason="blocked by the data policy until its terms, budget and spend owner are set")
            elif tcfg is None or not any(m in tcfg.models for m in teacher.get("models", [])):
                item.update(serving=False, reason="not configured on this gateway")
            elif not (type(tcfg.budget_tokens) is int and tcfg.budget_tokens > 0):
                item.update(serving=False, reason="no local budget on this gateway")
            else:
                item.update(serving=True, models=[m for m in teacher["models"] if m in tcfg.models], budget=self.status(name),
                            limits=self.limits(tcfg))
            out.append(item)
        return {"teachers": out}

    async def handle(self, req, ctx, name, rest):
        if name == "" and rest == "" and req.method == "GET":
            ctx.status = 200
            await send_simple(req.writer, 200, json.dumps(self.listing()).encode(), version=req.version)
            return req.keep_alive
        teacher, tcfg = self.resolve(name)
        if rest == "v1/models" and req.method == "GET":
            data = {"object": "list", "data": [{"id": m, "object": "model", "owned_by": name}
                                               for m in teacher["models"] if m in tcfg.models]}
            ctx.status = 200
            await send_simple(req.writer, 200, json.dumps(data).encode(), version=req.version)
            return req.keep_alive
        if rest == "budget" and req.method == "GET":
            ctx.status = 200
            await send_simple(req.writer, 200, json.dumps(self.status(name)).encode(), version=req.version)
            return req.keep_alive
        if rest.startswith("calls/") and req.method == "GET":
            return await self.poll(req, ctx, name, rest[len("calls/"):])
        if rest != "v1/chat/completions" or req.method != "POST":
            raise teacher_error(404, "teacher routes serve POST v1/chat/completions", "d153_not_found")
        body = await req.body.read(MAX_REQUEST)
        call = self.prepare(name, teacher, tcfg, body)
        if "respond-async" in (req.headers.get("prefer") or "").lower():
            self.expire()
            call_id = self.gw.state.new_id("call")
            entry = {"teacher": name, "token": ctx.token_name, "done": asyncio.Event(), "answer": None, "finished": None}
            self.calls[call_id] = entry
            task = asyncio.get_running_loop().create_task(self._background(entry, call, ctx.token_name))
            self.tasks.add(task)
            task.add_done_callback(self.tasks.discard)
            location = f"/teacher/{name}/calls/{call_id}"
            ctx.status = 202
            await send_simple(req.writer, 202, json.dumps({"call_id": call_id, "status": "pending", "poll": location}).encode(),
                              headers=[("Location", location), ("Preference-Applied", "respond-async")], version=req.version)
            return req.keep_alive
        # A tracked task, so that a gateway stop cancels and charges it before the logs close.
        task = asyncio.get_running_loop().create_task(self.execute(call, ctx.token_name))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        answer = await task
        ctx.status = answer.status
        await send_simple(req.writer, answer.status, answer.body, answer.content_type, answer.headers, version=req.version)
        return req.keep_alive

    def prepare(self, name, teacher, tcfg, body):
        """Validate one request and reserve its budget (no await in here, so the check and the reservation are atomic)."""
        try:
            obj = json.loads(body)
        except (ValueError, RecursionError):
            raise teacher_error(400, "the request body must be a JSON object", "d153_bad_request") from None
        if not isinstance(obj, dict):
            raise teacher_error(400, "the request body must be a JSON object", "d153_bad_request")
        model = obj.get("model") or next((m for m in teacher["models"] if m in tcfg.models), None)
        if model not in teacher["models"] or model not in tcfg.models or self.policy.teacher_excluded(model):
            raise teacher_error(400, "model must be one of the teacher's policy model names: " + ", ".join(teacher["models"]),
                                "d153_model_not_allowed")
        if obj.get("stream"):
            raise teacher_error(400, "teacher routes return the complete JSON response; set stream to false",
                                "d153_stream_not_supported")
        for field in REFUSED_FIELDS:
            if field in obj:
                raise teacher_error(400, f"the field {field!r} is gateway configuration or a provider side feature",
                                    "d153_field_not_allowed")
        for tool in obj.get("tools") or []:
            function = tool.get("function") if isinstance(tool, dict) else None
            if not isinstance(tool, dict) or tool.get("type") != "function" or not isinstance(function, dict) \
                    or str(function.get("name", "")).startswith("$"):
                raise teacher_error(400, "only client side function tools are allowed on teacher routes",
                                    "d153_provider_tool_denied")
        cap = tcfg.max_tokens_per_call
        limits = {k: obj[k] for k in ("max_tokens", "max_completion_tokens") if obj.get(k) is not None}
        for key, value in limits.items():
            if type(value) is not int or value <= 0 or value > cap:
                raise teacher_error(400, f"{key} must be a positive integer of at most {cap}", "d153_max_tokens")
        if not limits:
            obj["max_tokens"] = cap
        wanted = max(limits.values()) if limits else cap
        choices = obj.get("n", 1)
        if type(choices) is not int or not 1 <= choices <= MAX_CHOICES:
            raise teacher_error(400, f"n must be an integer from 1 to {MAX_CHOICES}", "d153_bad_request")
        reservation = len(body) + wanted * choices
        prices = tcfg.prices.get(model)
        # request bytes bound the prompt tokens from above; the output is at most max_tokens per choice
        reservation_usd = usd_of(prices, len(body), wanted * choices)
        status = self.status(name)
        if status["remaining_tokens"] < reservation:
            self.gw.state.log("teacher", event="budget_refused", reservation=reservation, **status)
            raise teacher_error(429, "the teacher's token budget does not cover this call", "d153_budget_exhausted")
        if tcfg.budget_usd is not None and status["remaining_usd"] < reservation_usd:
            self.gw.state.log("teacher", event="budget_refused", reservation=reservation, reservation_usd=round(reservation_usd, 6),
                              **status)
            raise teacher_error(429, "the teacher's USD budget does not cover this call", "d153_budget_exhausted")
        upstream_obj = dict(obj)
        upstream_obj["model"] = tcfg.models[model]
        upstream_obj.update(tcfg.extra_body)
        if tcfg.provider_pin:
            upstream_obj["provider"] = {"order": [tcfg.provider_pin], "allow_fallbacks": False, **tcfg.provider_extra}
        self.reserved[name] = self.reserved.get(name, 0) + reservation
        self.reserved_usd[name] = self.reserved_usd.get(name, 0.0) + reservation_usd
        return {"name": name, "tcfg": tcfg, "model": model, "body": body, "reservation": reservation,
                "reservation_usd": reservation_usd, "prices": prices,
                "upstream_body": json.dumps(upstream_obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")}

    async def execute(self, call, token_name):
        """The upstream call of a prepared request; always an Answer (errors included); releases the reservation."""
        name, reservation = call["name"], call["reservation"]
        try:
            return await self._execute(call, token_name)
        except HttpError as exc:
            return Answer(exc.status, exc.body or json.dumps({"error": {"message": exc.message}}).encode())
        finally:
            self.reserved[name] -= reservation
            self.reserved_usd[name] = max(0.0, self.reserved_usd.get(name, 0.0) - call["reservation_usd"])

    def charge(self, name, tokens, usd, **record):
        """Add one call's charge to the spend (kept in logs/teacher.jsonl, summed again at a restart)."""
        state = self.gw.state
        state.spent[name] = state.spent.get(name, 0) + tokens
        state.spent_usd[name] = state.spent_usd.get(name, 0.0) + usd
        state.log("teacher", teacher=name, charged=tokens, charged_usd=round(usd, 9), **record)

    async def _execute(self, call, token_name):
        name, tcfg, model, body, reservation = call["name"], call["tcfg"], call["model"], call["body"], call["reservation"]
        upstream_body = call["upstream_body"]
        headers = Headers([("Content-Type", "application/json"), ("Accept", "application/json"),
                           ("Authorization", "Bearer " + tcfg.key), ("Accept-Encoding", "identity"),
                           ("User-Agent", "d153-egress-gateway/1")])
        for k, v in tcfg.extra_headers.items():
            headers.set(k, v)
        started = time.time()
        async with self.semaphores[name]:
            try:
                resp = await self.gw.upstream.request("POST", tcfg.upstream_base_url + "/chat/completions", headers,
                                                      upstream_body, timeout=tcfg.timeout_sec)
                try:
                    data = await asyncio.wait_for(resp.read(MAX_RESPONSE), tcfg.timeout_sec)
                finally:
                    resp.close()
            except (OSError, asyncio.TimeoutError, ConnectionError, HttpError) as exc:
                # A call that never reached the provider costs nothing; one that
                # failed after it was sent may still be billed, so it is charged
                # its whole reservation (the budget errs on the safe side).
                unsent = isinstance(exc, (ConnectionRefusedError, socket.gaierror, ssl.SSLError))
                self.charge(name, 0 if unsent else reservation, 0.0 if unsent else call["reservation_usd"],
                            event="upstream_error", error=type(exc).__name__)
                raise teacher_error(502, "the teacher upstream could not be reached or answered too much",
                                    "d153_upstream_unreachable") from None
            except asyncio.CancelledError:
                # The gateway stopped during the call (an asynchronous call ends
                # with the process): the call may have been sent and billed, so
                # it is charged its whole reservation, which survives a restart.
                self.charge(name, reservation, call["reservation_usd"], event="cancelled",
                            seconds=round(time.time() - started, 3))
                raise
        parsed = None
        try:
            parsed = json.loads(data)
        except (ValueError, RecursionError):
            pass
        usage = parsed.get("usage") if isinstance(parsed, dict) and isinstance(parsed.get("usage"), dict) else {}
        if resp.status != 200:
            # an error answer is charged only what it reports (usually nothing)
            charged, _ = charge_of(usage, 0)
            self.charge(name, charged, usd_charge(usage, call["prices"], 0.0) if usage else 0.0, event="upstream_status",
                        status=resp.status, seconds=round(time.time() - started, 3))
            return Answer(resp.status, data, resp.headers.get("content-type") or "application/json")
        charged, reported = charge_of(usage, reservation)
        charged_usd = usd_charge(usage, call["prices"], call["reservation_usd"])
        if not reported:
            self.gw.state.log("teacher", teacher=name, event="usage_missing", charged=0, reservation=reservation)
        response_model = parsed.get("model") if isinstance(parsed, dict) else None
        provider = parsed.get("provider") if isinstance(parsed, dict) else None
        problem = None
        if not isinstance(parsed, dict) or not isinstance(parsed.get("choices"), list):
            problem = "the upstream response is not a chat completion"
        elif isinstance(response_model, str) and self.policy.teacher_excluded(response_model):
            problem = "the upstream answered with an excluded model"
        elif tcfg.provider_pin and isinstance(provider, str) \
                and provider_key(provider) not in {provider_key(n) for n in tcfg.response_providers}:
            problem = "the aggregator routed the call to another provider"
        elif tcfg.provider_pin and tcfg.require_provider and not isinstance(provider, str):
            problem = "the aggregator response names no provider, so the pin cannot be checked"
        if problem:
            self.charge(name, charged, charged_usd, event="refused_response", problem=problem, response_model=response_model,
                        provider=provider)
            raise teacher_error(502, problem, "d153_upstream_refused")
        rid = self.gw.state.new_id("tchr")
        fields = {
            "id": rid, "kind": "teacher", "ts": round(time.time(), 3), "teacher": name, "model": model,
            "request_sha256": hashlib.sha256(body).hexdigest(), "response_sha256": hashlib.sha256(data).hexdigest(),
            "usage": usage, "upstream_model": tcfg.models[model], "response_model": response_model,
            "upstream_request_sha256": hashlib.sha256(upstream_body).hexdigest(), "provider_pin": tcfg.provider_pin,
            "provider": provider if isinstance(provider, str) else None, "policy_sha256": self.policy.sha256,
            "gateway": "d153-egress/1",
        }
        store = self.gw.state.teacher_dir
        try:
            (store / (rid + ".json")).write_bytes(data)
            (store / (rid + ".request.json")).write_bytes(body)
            receipt = self.gw.state.issue(fields)
        except BaseException as exc:  # the call was answered and billed: it is charged even when it cannot be stored
            self.charge(name, charged, charged_usd, event="store_failed", error=type(exc).__name__)
            raise
        self.charge(name, charged, charged_usd, event="call", receipt_id=rid, model=model, usage=usage,
                    seconds=round(time.time() - started, 3), token=token_name)
        encoded = base64.b64encode(canonical_json(receipt).encode("utf-8")).decode("ascii")
        return Answer(200, data, resp.headers.get("content-type") or "application/json",
                      [("X-D153-Receipt-Id", rid), ("X-D153-Receipt", encoded)])

    # Asynchronous calls: POST with "Prefer: respond-async" answers 202 at once and
    # GET /teacher/<name>/calls/<id>?wait=S long polls (at most POLL_WAIT seconds
    # per request), so no single HTTP exchange waits for a long generation.

    async def _background(self, entry, call, token_name):
        try:
            entry["answer"] = await self.execute(call, token_name)
        except asyncio.CancelledError:
            entry["answer"] = Answer(503, json.dumps({"error": {"message": "the gateway stopped before the call ended",
                                                               "code": "d153_shutdown"}}).encode())
            raise
        finally:
            entry["finished"] = time.monotonic()
            entry["done"].set()

    def expire(self):
        now = time.monotonic()
        for call_id in [k for k, v in self.calls.items() if v["finished"] and now - v["finished"] > CALL_KEEP_SEC]:
            del self.calls[call_id]

    async def poll(self, req, ctx, name, call_id):
        self.expire()
        entry = self.calls.get(call_id)
        if entry is None or entry["teacher"] != name:
            raise teacher_error(404, "no such teacher call (finished calls are kept for 24 hours)", "d153_unknown_call")
        try:
            wait = min(float(parse_qs(req.query).get("wait", ["0"])[0]), POLL_WAIT)
        except ValueError:
            wait = 0.0
        if not entry["done"].is_set() and wait > 0:
            try:
                await asyncio.wait_for(entry["done"].wait(), wait)
            except asyncio.TimeoutError:
                pass
        if not entry["done"].is_set():
            ctx.status = 202
            await send_simple(req.writer, 202, json.dumps({"call_id": call_id, "status": "pending"}).encode(),
                              version=req.version)
            return req.keep_alive
        answer = entry["answer"]
        ctx.status = answer.status
        await send_simple(req.writer, answer.status, answer.body, answer.content_type, answer.headers, version=req.version)
        return req.keep_alive

    async def aclose(self):
        tasks = list(self.tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)


class Answer:
    """A finished teacher exchange as the client gets it."""

    def __init__(self, status, body, content_type="application/json", headers=()):
        self.status = status
        self.body = body
        self.content_type = content_type
        self.headers = list(headers)
