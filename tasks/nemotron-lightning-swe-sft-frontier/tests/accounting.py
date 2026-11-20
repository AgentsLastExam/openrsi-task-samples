"""Engine owned token accounting at the vLLM 0.26.0 scheduler output boundary.

Every engine core process loads this module through ``--scheduler-cls
accounting.CountingScheduler`` (``SchedulerConfig.get_scheduler_cls`` resolves
the qualname with ``resolve_obj_by_qualname``, ``vllm/config/scheduler.py``).
``serve.py`` puts this directory on ``sys.path`` before vLLM starts, and the
engine core processes inherit it.

What is counted: every token id the scheduler appends to a request and
returns in an ``EngineCoreOutput`` (reasoning, content, tool call text and the
stop token). Prompt tokens are not counted. Tokens of a step that the engine
discards because the request was aborted while that step ran are never
returned by the scheduler and are not counted (at most the in flight steps of
an aborted request, a few tokens).

Scheduling is unchanged. ``CountingScheduler`` subclasses the class the stock
configuration selects: ``AsyncScheduler`` when ``async_scheduling`` resolves
to true, which it does for the reference flags with either the Ray
(``RayExecutorV2``) or the multiprocessing executor (``vllm/config/vllm.py``).
The class refuses to start if the resolved configuration would have selected
the plain ``Scheduler``. Overridden methods call the base method first and
only read its result.

Ledger files: ``LIGHTNING_TOKEN_LEDGER`` names a directory. Each engine core
process creates its own ``engine-<dp index>-<pid>.jsonl`` there (exclusive
create, append only, mode 600). Lines:

* ``{"engine": {...}}`` header, written once;
* ``{"id": <internal id>, "tokens": n, "finished": false}`` a delta of
  tokens returned since the previous line for that id, flushed at most every
  ``FLUSH_SECONDS`` while the request runs;
* ``{"id": ..., "tokens": n, "finished": true, "reason": "stop"}`` the last
  delta when the request finishes with an output (stop, length, error,
  repetition);
* ``{"id": ..., "tokens": n, "finished": true, "cancelled": true, "status":
  "FINISHED_ABORTED"}`` when ``finish_requests`` ends the request from
  outside a step (client disconnect, error path), carrying any unflushed
  delta.

The sum of ``tokens`` over the lines of an id equals the number of token ids
the scheduler returned for it. v1 wrote one line per scheduler output; the
deltas carry the same sums with far fewer lines and no write per step in the
engine loop.
"""

from __future__ import annotations

import json
import os
import time

LEDGER_ENV = "LIGHTNING_TOKEN_LEDGER"
ENGINE_PREFIX = "engine-"
FORMAT = 1
FLUSH_SECONDS = 1.0
QUALNAME = "accounting.CountingScheduler"


class LedgerWriteError(RuntimeError):
    """A ledger write did not complete; the engine must not continue."""


class EngineLedger:
    """Append only JSON lines file owned by one engine core process."""

    def __init__(self, directory: str, dp_index: int, pid: int | None = None,
                 header: dict | None = None):
        if not directory or not os.path.isdir(directory):
            raise LedgerWriteError(f"{LEDGER_ENV} must name an existing directory")
        self.pid = os.getpid() if pid is None else int(pid)
        self.path = os.path.join(directory, f"{ENGINE_PREFIX}{int(dp_index)}-{self.pid}.jsonl")
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_APPEND | getattr(os, "O_CLOEXEC", 0)
        self.fd = os.open(self.path, flags, 0o600)
        info = {"format": FORMAT, "dp_index": int(dp_index), "pid": self.pid}
        info.update(header or {})
        self.write([{"engine": info}])

    def write(self, events: list[dict]) -> None:
        if not events:
            return
        raw = "".join(json.dumps(e, separators=(",", ":"), sort_keys=True) + "\n" for e in events).encode()
        view = memoryview(raw)
        while view:
            written = os.write(self.fd, view)
            if written <= 0:
                raise LedgerWriteError("engine ledger write made no progress")
            view = view[written:]

    def close(self) -> None:
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None


def _status_name(status) -> str:
    return getattr(status, "name", None) or str(status)


class CountingMixin:
    """Counting only overrides; mixed in front of the stock scheduler class.

    ``_d153_requires_async`` is true when the base is ``AsyncScheduler``: the
    resolved ``scheduler_config.async_scheduling`` must then be true, else the
    stock choice would have been ``Scheduler`` and counting would change
    scheduling.
    """

    _d153_requires_async: bool | None = None
    _d153_clock = staticmethod(time.monotonic)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        config = kwargs.get("vllm_config", args[0] if args else None)
        scheduler_config = getattr(config, "scheduler_config", None)
        resolved = getattr(scheduler_config, "async_scheduling", None)
        if self._d153_requires_async is not None and bool(resolved) != self._d153_requires_async:
            raise RuntimeError(
                "CountingScheduler base does not match the stock scheduler choice "
                f"(async_scheduling resolved to {resolved!r})")
        parallel = getattr(config, "parallel_config", None)
        dp_index = getattr(parallel, "data_parallel_index", None)
        if dp_index is None:
            dp_index = getattr(parallel, "data_parallel_rank", 0) or 0
        bases = [cls.__name__ for cls in type(self).__mro__[1:3]]
        self._d153_ledger = EngineLedger(os.environ.get(LEDGER_ENV, ""), dp_index,
                                         header={"bases": bases, "async_scheduling": resolved})
        self._d153_pending: dict[str, int] = {}
        self._d153_last_flush = self._d153_clock()

    def _d153_flush(self, extra: list[dict] | None = None) -> None:
        lines = [{"id": rid, "tokens": n, "finished": False}
                 for rid, n in self._d153_pending.items() if n]
        self._d153_pending.clear()
        self._d153_last_flush = self._d153_clock()
        self._d153_ledger.write(lines + (extra or []))

    def update_from_output(self, *args, **kwargs):
        result = super().update_from_output(*args, **kwargs)
        pending = self._d153_pending
        done = []
        for engine_core_outputs in result.values():
            for output in engine_core_outputs.outputs:
                rid = output.request_id
                count = len(output.new_token_ids)
                if output.finish_reason is not None:
                    done.append({"id": rid, "tokens": pending.pop(rid, 0) + count,
                                 "finished": True, "reason": str(output.finish_reason)})
                elif count:
                    pending[rid] = pending.get(rid, 0) + count
        if self._d153_clock() - self._d153_last_flush >= FLUSH_SECONDS:
            self._d153_flush(done)
        elif done:
            self._d153_ledger.write(done)
        return result

    def finish_requests(self, *args, **kwargs):
        result = super().finish_requests(*args, **kwargs)
        if result:
            status = args[1] if len(args) > 1 else kwargs.get("finished_status")
            name = _status_name(status)
            pending = self._d153_pending
            self._d153_ledger.write([
                {"id": request.request_id, "tokens": pending.pop(request.request_id, 0),
                 "finished": True, "cancelled": True, "status": name}
                for request in result])
        return result

    def shutdown(self, *args, **kwargs):
        try:
            self._d153_flush()
        finally:
            result = super().shutdown(*args, **kwargs)
        return result


def build(base: type, requires_async: bool | None) -> type:
    """Return ``CountingScheduler`` over ``base`` (a test may pass a fake)."""
    cls = type("CountingScheduler", (CountingMixin, base),
               {"_d153_requires_async": requires_async, "__module__": __name__,
                "__qualname__": "CountingScheduler"})
    return cls


def __getattr__(name: str):
    # Built on first access so that this module imports without vLLM (the
    # offline tests); vLLM resolves the qualname with getattr on the module.
    if name == "CountingScheduler":
        from vllm.v1.core.sched.async_scheduler import AsyncScheduler

        cls = build(AsyncScheduler, requires_async=True)
        globals()["CountingScheduler"] = cls
        return cls
    raise AttributeError(name)
