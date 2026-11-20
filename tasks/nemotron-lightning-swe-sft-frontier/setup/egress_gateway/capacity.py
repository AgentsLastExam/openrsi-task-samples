"""Capacity retries of the agent route (agent.capacity_retry; provider openai, POST responses with stream true).

Why (P6 Codex arm, 2026-10-19 06:39 KST): the ChatGPT Codex backend ended a
streamed response (HTTP 200) with an error event and response.failed, code
server_is_overloaded, no retry advice. codex 0.162.1 maps that code to
CodexErr::ServerOverloaded ("Selected model is at capacity"), which it retries
only when the error carries a Retry-After (protocol/src/error.rs retry_delay),
so the turn failed, codex exec exited 1 and the run ended after 45 agent hours.
Before the failure the client had already received 21 reasoning items of that
response, so the gateway could not have sent the request again unseen.

A capacity failure is a response.failed (or error) event whose error has code
server_is_overloaded (or another of CAPACITY_CODES) or type
service_unavailable_error (or another of CAPACITY_TYPES), an HTTP 503 or 529,
or an HTTP 429 whose error says the same. A usage limit is never one (an error
of type or code usage_limit_reached and the like, a plan_type, resets_at or
rate_limit_reached_type in the error, an x-codex-rate-limit-reached-type
header, a rate limit window at 100 percent in the headers or in a
codex.rate_limits event), and neither is an auth failure (401 and 403 keep
their own handling: one refresh on 401). What the agent route does with one:

* in place, while no output item or text delta has reached the client: the
  failure is held back, the client gets ": keep-alive" comments every
  keepalive_sec, and after a jittered exponential delay (first_delay_sec
  doubling up to max_delay_sec, minus up to jitter of it) the same request
  goes to the provider again (with the current login; a 401 leads to one
  refresh as for any request). The new attempt's events follow the ones the
  client already has (its HTTP head is not sent again; a second
  response.created only replaces the response id codex keeps). In place
  waits are bounded by how long the client may go without news: inside the
  stream, stream_hold_sec since the last event it got (codex's stream idle
  timer counts events, not comments: 300 s by default, the P6 layer sets
  1800 s); before the HTTP head, head_hold_sec since the request came in (a
  Cloudflare tunnel answers 524 when no head comes within 100 s).
* handed back, when output has reached the client already or the next wait
  does not fit the hold: the failure goes to the client with retry advice, a
  Retry-After header for an HTTP failure and "headers": {"retry-after":
  "<seconds>"} inside the error of response.failed for a stream failure
  (codex 0.162.1 reads both: codex-api/src/sse/responses_error.rs and
  http-client/src/retry_after.rs; it waits that long and sends the request
  again with the items it already got, one of its stream_max_retries).
  Advice the provider gave itself is kept as it is.
* Every capacity failure from the first one until a response completes is
  one episode: delays grow along the episode, in place and handed back
  alike, and once the episode is max_total_sec old a failure goes to the
  client unchanged (the client's own policy decides; codex 0.162.1 then
  stops). A failure that comes max_total_sec or more after the one before
  it starts a new episode, so an episode no completion ended (the run
  stopped on it) does not refuse retries to a later run on the same gateway.

Each step is logged in logs/events.jsonl (agent_capacity_retry,
agent_capacity_advice, agent_capacity_gave_up, agent_capacity_recovered) and,
with the transcript on, as an upstream_retry record with the bytes the client
did not get as they came from the provider. Screening, receipts and the model
allowlist are unchanged: a retry sends the screened request body again.
"""
from __future__ import annotations

import json
import math
import random
import re
import time

# Error codes and types of a provider at capacity (the first ones were seen live; the others are the same
# condition under names other OpenAI endpoints use).
CAPACITY_CODES = frozenset({"server_is_overloaded", "model_at_capacity", "engine_overloaded", "overloaded"})
CAPACITY_TYPES = frozenset({"service_unavailable_error", "server_overloaded", "overloaded_error"})
CAPACITY_STATUSES = frozenset({503, 529})
# Statuses whose body is read to classify them before the head reaches the client.
CHECKED_STATUSES = frozenset({429, 503, 529})
# A plan's usage, quota or balance is used up (usage_limit_reached, usage_not_included, insufficient_quota,
# project_spend_limit_exceeded, the balance and depleted codes and the like): never retried, never advised.
USAGE_HINTS = ("usage", "quota", "limit_reached", "spend_limit", "balance", "depleted")
USAGE_FIELDS = ("plan_type", "resets_at", "rate_limit_reached_type")
AUTH_MARKERS = frozenset({"invalid_api_key", "token_expired", "token_invalidated", "unauthorized", "authentication_error",
                          "permission_error", "account_deactivated", "invalid_authentication"})
# Events that carry no model output: a failure after only these is retried in place.
PRE_OUTPUT_EVENTS = frozenset({"response.created", "response.in_progress", "response.queued", "response.metadata",
                               "codex.response.metadata", "codex.rate_limits"})
COMPLETED_EVENTS = frozenset({"response.completed", "response.incomplete", "response.done"})
KEEPALIVE = b": keep-alive\n\n"
USED_PERCENT = re.compile(r"^x-codex-[a-z0-9-]*used-percent$")
LINE_BREAK = re.compile(rb"\r\n|\r|\n")
DEFAULTS = {"first_delay_sec": 15.0, "max_delay_sec": 300.0, "max_total_sec": 1800.0, "jitter": 0.2,
            "stream_hold_sec": 240.0, "head_hold_sec": 60.0, "keepalive_sec": 15.0}


class Settings:
    """[agent.capacity_retry] of the configuration (DEFAULTS; enabled by default)."""

    def __init__(self, raw=None):
        raw = {} if raw is None else raw
        if not isinstance(raw, dict):
            raise ValueError("agent.capacity_retry is a table")
        unknown = set(raw) - set(DEFAULTS) - {"enabled"}
        if unknown:
            raise ValueError("agent.capacity_retry has no key " + ", ".join(sorted(unknown)))
        self.enabled = raw.get("enabled", True)
        if not isinstance(self.enabled, bool):
            raise ValueError("agent.capacity_retry.enabled is true or false")
        try:
            values = {k: float(raw.get(k, d)) for k, d in DEFAULTS.items()}
        except (TypeError, ValueError):
            raise ValueError("agent.capacity_retry times are numbers of seconds") from None
        if not all(math.isfinite(v) for v in values.values()):
            raise ValueError("agent.capacity_retry values are finite")
        if not 0 <= values["jitter"] < 1:
            raise ValueError("agent.capacity_retry.jitter is at least 0 and below 1")
        if min(v for k, v in values.items() if k != "jitter") <= 0:
            raise ValueError("agent.capacity_retry times are positive")
        if values["first_delay_sec"] > values["max_delay_sec"]:
            raise ValueError("agent.capacity_retry.first_delay_sec is at most max_delay_sec")
        self.first = values["first_delay_sec"]
        self.max_delay = values["max_delay_sec"]
        self.max_total = values["max_total_sec"]
        self.jitter = values["jitter"]
        self.stream_hold = values["stream_hold_sec"]
        self.head_hold = values["head_hold_sec"]
        self.keepalive = values["keepalive_sec"]

    def describe(self):
        return {"enabled": self.enabled, "first_delay_sec": self.first, "max_delay_sec": self.max_delay,
                "max_total_sec": self.max_total, "jitter": self.jitter, "stream_hold_sec": self.stream_hold,
                "head_hold_sec": self.head_hold, "keepalive_sec": self.keepalive}


class Plan:
    """What to do with one capacity failure: retry (in place, after delay seconds), advise (hand it back with
    delay as retry advice) or give_up (hand it back unchanged); reason says why it is not retried in place
    (output_relayed, hold or budget)."""

    def __init__(self, action, delay, attempt, elapsed, reason=None):
        self.action, self.delay, self.attempt, self.elapsed, self.reason = action, delay, attempt, elapsed, reason


class Episode:
    """The capacity failures since the first one that no completed response and no pause of max_total_sec has
    followed (shared by the route)."""

    def __init__(self, settings, *, clock=time.monotonic, rng=random.random):
        self.settings = settings
        self.clock = clock
        self.rng = rng
        self.since = None
        self.last = None  # when the latest failure came
        self.failures = 0

    def delay(self, attempt):
        """The jittered delay before attempt (1 for the first retry)."""
        s = self.settings
        base = min(s.first * 2 ** min(attempt - 1, 32), s.max_delay)
        return base * (1 - s.jitter * self.rng())

    def plan(self, *, silence, hold, can_hold):
        """Notes one failure and plans it. silence: how long the client has gone without news; hold: how long it
        may; can_hold False: in place is out (output reached the client, or the response is not an event stream)."""
        now = self.clock()
        if self.since is None or now - self.last >= self.settings.max_total:
            self.since, self.failures = now, 0
        self.last = now
        self.failures += 1
        elapsed = now - self.since
        delay = self.delay(self.failures)
        remaining = self.settings.max_total - elapsed
        if remaining <= 0:
            return Plan("give_up", 0, self.failures, elapsed, "budget")
        if can_hold and delay <= remaining and silence + delay <= hold:
            return Plan("retry", delay, self.failures, elapsed)
        reason = "output_relayed" if not can_hold else ("budget" if delay > remaining else "hold")
        return Plan("advise", max(1, math.ceil(min(delay, remaining))), self.failures, elapsed, reason)

    def advice(self):
        """Retry advice (seconds) for a failure handed back without a new plan of its own: the episode's next
        delay within what is left of it; None once the episode is max_total_sec old."""
        if self.since is None:
            return max(1, math.ceil(self.delay(1)))
        remaining = self.settings.max_total - (self.clock() - self.since)
        if remaining <= 0:
            return None
        return max(1, math.ceil(min(self.delay(self.failures + 1), remaining)))

    def recovered(self):
        """(failures, seconds) of the episode a completed response just ended, else None."""
        if self.since is None:
            return None
        out = (self.failures, self.clock() - self.since)
        self.since, self.last, self.failures = None, None, 0
        return out


# Classification.

def _labels(error):
    return [error[k].lower() for k in ("type", "code") if isinstance(error.get(k), str)]


def error_class(error):
    """usage, auth, capacity or None for a provider error object."""
    if not isinstance(error, dict):
        return None
    labels = _labels(error)
    if any(h in label for label in labels for h in USAGE_HINTS) or any(error.get(k) is not None for k in USAGE_FIELDS):
        return "usage"
    if any(label in AUTH_MARKERS for label in labels):
        return "auth"
    if (isinstance(error.get("code"), str) and error["code"].lower() in CAPACITY_CODES) or \
            (isinstance(error.get("type"), str) and error["type"].lower() in CAPACITY_TYPES):
        return "capacity"
    return None


def headers_usage_limited(headers):
    """True when the provider's rate limit headers say a usage limit is reached (a reached type, a window at 100)."""
    items = getattr(headers, "items", headers)
    for key, value in (items() if callable(items) else items):
        low = key.lower()
        if low == "x-codex-rate-limit-reached-type" and value.strip():
            return True
        if USED_PERCENT.match(low):
            try:
                if float(value) >= 100:
                    return True
            except ValueError:
                continue
    return False


def rate_event_exhausted(obj):
    """True for a codex.rate_limits event that names a reached limit or a window at 100 percent."""
    if not isinstance(obj, dict):
        return False
    if obj.get("rate_limit_reached_type"):
        return True
    limits = obj.get("rate_limits")
    if not isinstance(limits, dict):
        return False
    for window in limits.values():
        used = window.get("used_percent") if isinstance(window, dict) else None
        if isinstance(used, (int, float)) and not isinstance(used, bool) and used >= 100:
            return True
    return False


def body_error(data):
    """The error object of a JSON error body, else None."""
    try:
        obj = json.loads(data)
    except (ValueError, RecursionError, UnicodeDecodeError):
        return None
    if not isinstance(obj, dict):
        return None
    return obj.get("error") if isinstance(obj.get("error"), dict) else obj


def status_class(status, headers, data):
    """usage, auth, capacity or None for an HTTP failure of the provider (status, headers, body)."""
    if status in (401, 403):
        return "auth"
    error = body_error(data)
    kind = error_class(error)
    if kind == "usage" or headers_usage_limited(headers):
        return "usage"
    if kind == "auth":
        return "auth"
    if status in CAPACITY_STATUSES or (status == 429 and kind == "capacity"):
        return "capacity"
    return None


def safe_code(error):
    """The error's code (else its type) when it is a short plain label, for the logs."""
    if not isinstance(error, dict):
        return None
    for key in ("code", "type"):
        value = error.get(key)
        if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,64}", value):
            return value
    return None


# Event stream framing.

class EventBlocks:
    """Splits an event stream into whole events, each as its raw bytes up to and including the blank line."""

    def __init__(self):
        self.buffer = b""
        self.start = 0   # where the current event begins
        self.scan = 0    # where the next line begins

    def feed(self, data):
        if self.start:
            self.buffer, self.scan, self.start = self.buffer[self.start:], self.scan - self.start, 0
        self.buffer += data
        blocks = []
        while True:
            lf = self.buffer.find(b"\n", self.scan)
            cr = self.buffer.find(b"\r", self.scan)
            if cr != -1 and (lf == -1 or cr < lf):
                if cr + 1 >= len(self.buffer):
                    break  # a CR at the end may be the first half of CRLF
                end, nxt = cr, cr + 2 if self.buffer[cr + 1:cr + 2] == b"\n" else cr + 1
            elif lf != -1:
                end, nxt = lf, lf + 1
            else:
                break
            empty = end == self.scan
            self.scan = nxt
            if empty:
                blocks.append(self.buffer[self.start:nxt])
                self.start = nxt
        return blocks

    def close(self):
        """The bytes of an unfinished last event (the stream ended without its blank line)."""
        rest = self.buffer[self.start:]
        self.buffer, self.start, self.scan = b"", 0, 0
        return rest


def parse_block(raw):
    """(event name, decoded data or None, has data) of one raw event."""
    name, data = None, []
    for line in LINE_BREAK.split(raw):
        if not line or line.startswith(b":"):
            continue
        field, _, value = line.partition(b":")
        if value.startswith(b" "):
            value = value[1:]
        if field == b"event":
            name = value.decode("utf-8", "replace")
        elif field == b"data":
            data.append(value)
    if not data:
        return name, None, False
    try:
        obj = json.loads(b"\n".join(data))
    except (ValueError, RecursionError, UnicodeDecodeError):
        obj = None
    return name, obj, True


def event_type(name, obj):
    if isinstance(obj, dict) and isinstance(obj.get("type"), str):
        return obj["type"]
    return name


def failed_error(obj):
    response = obj.get("response") if isinstance(obj, dict) else None
    return response.get("error") if isinstance(response, dict) else None


def has_advice(error):
    headers = error.get("headers") if isinstance(error, dict) else None
    return isinstance(headers, dict) and any(isinstance(k, str) and k.lower() in ("retry-after", "retry-after-ms")
                                             for k in headers)


def advised_block(raw, obj, seconds):
    """The raw response.failed event with "headers": {"retry-after": seconds} added to its error (other lines kept)."""
    error = failed_error(obj)
    headers = error.get("headers") if isinstance(error.get("headers"), dict) else {}
    error["headers"] = dict(headers, **{"retry-after": str(int(seconds))})
    data = b"data: " + json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    lines, placed = [], False
    for line in LINE_BREAK.split(raw):
        if not line:
            continue
        if line.split(b":", 1)[0] == b"data":
            if not placed:
                lines.append(data)
                placed = True
            continue
        lines.append(line)
    return b"\n".join(lines) + b"\n\n"
