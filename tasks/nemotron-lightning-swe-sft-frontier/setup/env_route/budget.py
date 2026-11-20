"""The route's budgets and the proposer login's plan check.

Budgets (``[budget]`` of the route configuration; each a hard stop, none
carried over between runs because each run gets a fresh state directory):

* ``max_chains``: chains Work may start (``generate`` and ``build``);
* ``max_episodes``: proposer episodes, first ones and revisions;
* ``tokens``: proposer tokens, charged per episode as the input plus output
  tokens Codex reports (``turn.completed`` usage, cached input included), plus
  ``review_tokens`` per rubric review (Harbor's Codex reviewer reports no
  token count to the route; a planning value, INFERRED);
* ``usd``: only on the backup route (an OpenAI API key, ``proposer.route =
  "api_key"``), charged at ``[budget.prices]`` per million tokens; a ChatGPT
  login has no per token price but a weekly plan quota.

Concurrent steps cannot pass a limit together: an episode starts only through
``reserve_episode``, which, under the lock, counts the episodes in flight with
the finished ones and holds ``episode_reserve_tokens`` (and
``episode_reserve_usd``) until ``charge_episode`` settles them to the usage
Codex reported (or ``release_episode`` gives them back); a rubric review holds
``review_tokens`` the same way (``reserve_review``, ``settle_review``). A
start is refused when the finished, the in flight and the reserved amounts
plus its own would pass a limit. An episode that runs past its reserve is
charged what it used, so the token budget is exact only to within one
episode's overrun per concurrent episode (INFERRED bound; the reserve is a
planning value).

An episode that ends without usage it can report (an infrastructure error,
an exception in the runner, the service stopped or killed during it) is
charged at least its reserve (``estimated`` in ``budget.jsonl``): the
proposer may have spent tokens, hours into an episode, before it failed.
Every reservation is written to ``budget.jsonl`` (a ``reserve`` row, closed
by its ``episode`` or ``release`` row), so a restart finds the reservations
the stopped process left open and charges each at its reserve
(``settle_crashed``) before any step starts.

The plan check: on the ChatGPT route every episode first reads the login
file of the proposer's gateway (read only: never refreshed, never locked,
never printed; ``egress_gateway.chatgpt.describe``) and starts only while the
access token is valid and the plan type is one of ``proposer.allowed_plans``.
In P7 a refresh that came back on plan ``free`` ended the run, since a free
plan does not serve the model; here the route pauses its episodes instead,
and ``status`` says why.
"""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path


class Budget:
    def __init__(self, cfg, log_path):
        self.cfg = cfg
        self.path = Path(log_path)
        self.lock = threading.Lock()
        self.chains = self.episodes = self.reviews = 0
        self.tokens = 0
        self.usd = 0.0
        # In memory only: steps of this process that hold a reservation.
        self.episodes_inflight = self.reviews_inflight = 0
        self.reserved_tokens = 0
        self.reserved_usd = 0.0
        # Reservations written to the log and not yet closed, per chain (a previous process's are crashed ones).
        self.open = {}
        if self.path.exists():
            for line in self.path.read_text().splitlines():
                try:
                    self._add(json.loads(line))
                except (ValueError, KeyError, TypeError):
                    continue
        self.crashed = {chain: n for chain, n in self.open.items() if n > 0}

    def _add(self, row):
        kind = row["kind"]
        chain = row.get("chain")
        if kind == "reserve":
            self.open[chain] = self.open.get(chain, 0) + 1
            return
        if kind in ("episode", "release") and row.get("reserved") and self.open.get(chain, 0) > 0:
            self.open[chain] -= 1
        if kind == "release":
            return
        if kind == "chain":
            self.chains += 1
        elif kind == "episode":
            self.episodes += 1
        elif kind == "review":
            self.reviews += 1
        self.tokens += int(row.get("tokens") or 0)
        self.usd += float(row.get("usd") or 0.0)

    def _write(self, row, *, settle_episode=False):
        with self.lock:
            if settle_episode:
                self._unreserve_episode()
            self._append(row)

    def _append(self, row):
        """Count and log one row (the caller holds the lock)."""
        row = {"ts": round(time.time(), 3), **row}
        self._add(row)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path, "a", encoding="utf-8") as stream:
            stream.write(json.dumps(row, sort_keys=True) + "\n")
            stream.flush()
            os.fsync(stream.fileno())

    def usd_of(self, usage):
        prices = self.cfg.prices
        if self.cfg.route != "api_key" or not prices:
            return 0.0
        inp = int(usage.get("input_tokens") or 0)
        cached = min(inp, int(usage.get("cached_input_tokens") or 0))
        out = int(usage.get("output_tokens") or 0)
        return ((inp - cached) * prices["input_per_mtok"] + cached * prices.get("cached_input_per_mtok", prices["input_per_mtok"])
                + out * prices["output_per_mtok"]) / 1e6

    @staticmethod
    def tokens_of(usage):
        return int(usage.get("input_tokens") or 0) + int(usage.get("output_tokens") or 0)

    def chain_refusal(self):
        if self.cfg.max_chains is not None and self.chains >= self.cfg.max_chains:
            return "the route's chain budget is spent"
        return self.episode_refusal()

    def episode_refusal(self):
        """Why one more episode may not start now (finished, in flight and reserved counted), or None."""
        c = self.cfg
        if c.max_episodes is not None and self.episodes + self.episodes_inflight >= c.max_episodes:
            return "the route's episode budget is spent"
        if c.tokens is not None and self.tokens + self.reserved_tokens + c.episode_reserve_tokens > c.tokens:
            return "the route's token budget is spent"
        if c.usd is not None and self.usd + self.reserved_usd + c.episode_reserve_usd > c.usd:
            return "the route's USD budget is spent"
        return None

    def review_refusal(self):
        c = self.cfg
        if c.tokens is not None and self.tokens + self.reserved_tokens + c.review_tokens > c.tokens:
            return "the route's token budget is spent"
        return None

    def reserve_episode(self, chain_id=None):
        """Check and hold one episode's reserve atomically: None when held, else the refusal.

        With ``chain_id`` the reservation is also written to the log, so a restart charges it if this process
        stops before the episode is charged or released."""
        with self.lock:
            refusal = self.episode_refusal()
            if refusal is None:
                self.episodes_inflight += 1
                self.reserved_tokens += self.cfg.episode_reserve_tokens
                self.reserved_usd += self.cfg.episode_reserve_usd or 0.0
                if chain_id is not None:
                    self._append({"kind": "reserve", "chain": chain_id})
            return refusal

    def release_episode(self, chain_id=None):
        """Give back an episode's reserve without a charge (the episode never started)."""
        with self.lock:
            self._unreserve_episode()
            if chain_id is not None and self.open.get(chain_id, 0) > 0:
                self._append({"kind": "release", "chain": chain_id, "reserved": True})

    def estimate(self, usage):
        """(tokens, usd) of an episode that ended without reliable usage: at least its reserve."""
        tokens = max(self.tokens_of(usage), self.cfg.episode_reserve_tokens)
        usd = self.usd_of(usage)
        if self.cfg.route == "api_key":
            usd = max(usd, self.cfg.episode_reserve_usd or 0.0)
        return tokens, usd

    def settle_crashed(self):
        """Charge, at its reserve, every reservation a stopped process left open; the number charged."""
        count = 0
        with self.lock:
            for chain_id, n in sorted(self.crashed.items()):
                for _ in range(n):
                    if self.open.get(chain_id, 0) <= 0:
                        break
                    tokens, usd = self.estimate({})
                    self._append({"kind": "episode", "chain": chain_id, "tokens": tokens, "usd": round(usd, 6),
                                  "usage": {}, "estimated": "crashed", "reserved": True})
                    count += 1
            self.crashed = {}
        return count

    def _unreserve_episode(self):
        if self.episodes_inflight > 0:
            self.episodes_inflight -= 1
            self.reserved_tokens = max(0, self.reserved_tokens - self.cfg.episode_reserve_tokens)
            self.reserved_usd = max(0.0, self.reserved_usd - (self.cfg.episode_reserve_usd or 0.0))

    def reserve_review(self):
        with self.lock:
            refusal = self.review_refusal()
            if refusal is None:
                self.reviews_inflight += 1
                self.reserved_tokens += self.cfg.review_tokens
            return refusal

    def settle_review(self, chain_id, reviewed):
        """End a review's reserve; charge it when the review ran."""
        with self.lock:
            if self.reviews_inflight > 0:
                self.reviews_inflight -= 1
                self.reserved_tokens = max(0, self.reserved_tokens - self.cfg.review_tokens)
        if reviewed:
            self.charge_review(chain_id)

    def charge_chain(self, chain_id):
        self._write({"kind": "chain", "chain": chain_id})

    def charge_episode(self, chain_id, usage, *, reserved=True, estimate=None):
        """Charge an episode's usage; with ``reserved`` its reserve is settled in the same step.

        ``estimate`` (the reason, such as ``infra``) charges at least the reserve, for an episode whose reported
        usage may be missing or short."""
        usage = usage or {}
        tokens, usd = self.estimate(usage) if estimate else (self.tokens_of(usage), self.usd_of(usage))
        row = {"kind": "episode", "chain": chain_id, "tokens": tokens, "usd": round(usd, 6), "reserved": reserved,
               "usage": {k: usage.get(k) for k in ("input_tokens", "cached_input_tokens", "output_tokens")}}
        if estimate:
            row["estimated"] = str(estimate)
        self._write(row, settle_episode=reserved)

    def charge_review(self, chain_id):
        self._write({"kind": "review", "chain": chain_id, "tokens": self.cfg.review_tokens})

    def status(self):
        c = self.cfg
        out = {"chains": {"used": self.chains, "budget": c.max_chains},
               "episodes": {"used": self.episodes, "running": self.episodes_inflight, "budget": c.max_episodes},
               "tokens": {"spent": self.tokens, "reserved": self.reserved_tokens, "budget": c.tokens,
                          "left": None if c.tokens is None else max(0, c.tokens - self.tokens - self.reserved_tokens)},
               "rubric_reviews": self.reviews}
        if c.route == "api_key" and c.usd is not None:
            out["usd"] = {"spent": round(self.usd, 4), "budget": c.usd,
                          "left": round(max(0.0, c.usd - self.usd - self.reserved_usd), 4)}
        return out


class PlanCheck:
    """Whether the proposer's ChatGPT login may serve an episode now (read only)."""

    def __init__(self, route, auth_file=None, allowed_plans=(), *, reader=None, clock=time.time):
        self.route = route
        self.auth_file = Path(auth_file) if auth_file else None
        self.allowed = tuple(allowed_plans)
        self.reader = reader
        self.clock = clock
        self.last = None

    def _describe(self):
        if self.reader is not None:
            return self.reader()
        from egress_gateway import chatgpt
        return chatgpt.describe(chatgpt.load_auth_file(self.auth_file), self.clock())

    def check(self):
        """(ok, info): info is what status may show (plan type, seconds left, the reason)."""
        if self.route != "chatgpt":
            self.last = {"route": self.route, "ok": True}
            return True, self.last
        try:
            info = self._describe()
        except Exception as exc:  # noqa: BLE001  (an unreadable login pauses episodes)
            self.last = {"route": "chatgpt", "ok": False, "reason": f"the login is unreadable ({type(exc).__name__})"}
            return False, self.last
        plan = info.get("plan_type")
        left = info.get("access_seconds_left")
        reason = None
        if plan not in self.allowed:
            reason = f"the login's plan type is {plan!r}, not one of {list(self.allowed)}"
        elif left is None or left <= 0:
            reason = "the login's access token has expired"
        elif not info.get("refresh_token_present"):
            reason = "the login has no refresh token"
        self.last = {"route": "chatgpt", "ok": reason is None, "plan_type": plan, "access_seconds_left": left,
                     **({"reason": reason} if reason else {})}
        return reason is None, self.last
