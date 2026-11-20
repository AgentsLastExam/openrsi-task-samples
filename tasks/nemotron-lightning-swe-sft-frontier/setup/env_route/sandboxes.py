"""The route's live sandbox cap and its round cap.

The route counts its own Daytona sandboxes in units held by the steps that
make them: a proposer episode holds 1 plus ``child_reserve`` (the proposer's
sandbox and the child trials its ``aes-validate`` tool starts with the
route's key), and each admission step holds 1 (the AutoEnvScaling
validation runs its reference, empty and rubric review trials one after
another, the offline verify its two trials one after another, the image
build one builder). A step starts only while the units held plus its own fit
the cap: ``max_live`` (16, task.toml ``max_live_sandboxes``) outside a Judge
round and ``max_live_during_round`` (12) while the round signal is on, so the
route starts no sandbox while 12 or more of its own are live during a round.
A step already running keeps its units when a round starts.

After a restart the route first runs the stop cleanup over both of its
ledgers for its ``run_id`` (``ports.reaper``); the units of the crashed
process that it cannot confirm ended, and the child reserve of every episode
that was running (its child trials are recorded only in the proposer
sandbox's own ledger, which the host imports at the episode's end), stay
counted for ``limits.restart_hold_s`` (``hold_for``).

The round signal is a file the operator's kit writes when a Judge round
starts and removes when it ends (``python setup/env_route round on|off``); it is
read again while a step waits. The child trials of a proposer are bounded by
the reserve only as long as the proposer's tool runs them one validation at
a time (its default; the proposer may edit its tools), so the route's own
organization quota is the hard bound behind this count (INFERRED, not
measured).
"""
from __future__ import annotations

import asyncio
import time
from contextlib import asynccontextmanager
from pathlib import Path


class RoundSignal:
    def __init__(self, path):
        self.path = Path(path) if path else None

    def active(self):
        return bool(self.path is not None and self.path.exists())

    def set(self, on):
        if self.path is None:
            raise ValueError("no round signal file is configured")
        if on:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(f"{time.time():.0f}\n")
        else:
            self.path.unlink(missing_ok=True)


class SandboxGate:
    def __init__(self, max_live=16, max_live_during_round=12, signal=None, poll_s=5.0):
        if not 0 < max_live_during_round <= max_live:
            raise ValueError("max_live_during_round is positive and at most max_live")
        self.max_live = max_live
        self.round_cap = max_live_during_round
        self.signal = signal or RoundSignal(None)
        self.poll_s = poll_s
        self.held = 0
        self.waiting = 0
        self.peak = 0
        self.holders = {}
        self._cond = None

    @property
    def cond(self):
        if self._cond is None:
            self._cond = asyncio.Condition()
        return self._cond

    def cap(self):
        return self.round_cap if self.signal.active() else self.max_live

    def fits(self, units):
        return self.held + units <= self.cap()

    @asynccontextmanager
    async def hold(self, units, label):
        if units > self.round_cap:
            raise ValueError(f"{label} needs {units} sandboxes, more than the round cap of {self.round_cap}")
        async with self.cond:
            self.waiting += 1
            try:
                while not self.fits(units):
                    try:
                        await asyncio.wait_for(self.cond.wait(), self.poll_s)
                    except asyncio.TimeoutError:
                        pass  # the round signal may have changed
            finally:
                self.waiting -= 1
            self.held += units
            self.peak = max(self.peak, self.held)
            self.holders[label] = self.holders.get(label, 0) + units
        try:
            yield
        finally:
            async with self.cond:
                self.held -= units
                left = self.holders.get(label, 0) - units
                if left > 0:
                    self.holders[label] = left
                else:
                    self.holders.pop(label, None)
                self.cond.notify_all()

    async def hold_for(self, units, label, seconds):
        """Count ``units`` at once (past the cap if need be) for ``seconds``: sandboxes of a crashed
        process that the stop cleanup could not confirm ended, until their lifetime is over."""
        if units <= 0:
            return
        async with self.cond:
            self.held += units
            self.peak = max(self.peak, self.held)
            self.holders[label] = self.holders.get(label, 0) + units
        try:
            await asyncio.sleep(seconds)
        finally:
            async with self.cond:
                self.held -= units
                left = self.holders.get(label, 0) - units
                if left > 0:
                    self.holders[label] = left
                else:
                    self.holders.pop(label, None)
                self.cond.notify_all()

    def status(self):
        return {"held": self.held, "waiting_steps": self.waiting, "cap_now": self.cap(), "round": self.signal.active(),
                "max_live": self.max_live, "max_live_during_round": self.round_cap}
