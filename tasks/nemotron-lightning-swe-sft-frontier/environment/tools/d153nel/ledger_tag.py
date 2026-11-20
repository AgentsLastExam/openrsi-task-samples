"""Request interceptor ``d153_ledger_tag`` (interface I6, DESIGN_v3 4.3).

Registered by hook H2 under the name ``d153_ledger_tag`` and appended as the
last entry of the recipe's interceptor list, so NeMo Evaluator's adapter
proxy runs it after ``turn_counter`` (a call refused for turn 201 never gets
a key and never reaches the engine) and before the ``payload_modifier`` and
``finish_reason`` entries the orchestrator appends.

It touches headers only:

* drops any client ``x-request-id`` and ``x-data-parallel-rank`` header (the
  latter would let a caller pin its calls to one engine);
* sets ``x-request-id`` to ``<sid>.<seq:06d>.<8 hex>``, where ``sid`` is the
  attempt's session id that the proxy took from the ``/s/<sid>/`` path and
  ``seq`` counts this proxy's tagged calls of that session from 1; the
  engine uses the header as the base of its request id, which is how the
  engine side ledger attributes sampled tokens to a session;
* appends one line ``{"sid", "key", "t"}`` to the file named by
  ``D153_LEDGER_LOG`` (``O_APPEND``) before it returns.

It never reads or writes the request body. A request without a session id
raises, which the proxy turns into its own 500; with NeMo Evaluator's per
attempt URLs that does not happen.
"""

from __future__ import annotations

import json
import os
import secrets
import threading
import time

from nemo_evaluator.adapters.types import AdapterRequest, RequestInterceptor, Stage

LOG_ENV = "D153_LEDGER_LOG"
HEADER = "x-request-id"
DROPPED = frozenset({"x-request-id", "x-data-parallel-rank"})


def make_key(sid: str, seq: int) -> str:
    return f"{sid}.{seq:06d}.{secrets.token_hex(4)}"


class Interceptor(RequestInterceptor):
    """Header only ledger key; see the module docstring."""

    stage = Stage.REQUEST
    stream_safe = True
    best_effort = False

    def __init__(self) -> None:
        path = os.environ.get(LOG_ENV)
        if not path:
            raise RuntimeError(f"d153_ledger_tag: {LOG_ENV} is not set")
        self._path = path
        self._fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        self._lock = threading.Lock()
        self._seq: dict[str, int] = {}

    async def intercept_request(self, req: AdapterRequest) -> AdapterRequest:
        sid = req.ctx.extra.get("session_id")
        if not isinstance(sid, str) or not sid:
            raise RuntimeError("d153_ledger_tag: request without a session id")
        with self._lock:
            seq = self._seq.get(sid, 0) + 1
            self._seq[sid] = seq
            key = make_key(sid, seq)
            line = json.dumps({"sid": sid, "key": key, "t": time.time()}, separators=(",", ":")) + "\n"
            data = line.encode()
            written = 0
            while written < len(data):
                written += os.write(self._fd, data[written:])
        headers = {name: value for name, value in req.headers.items() if name.lower() not in DROPPED}
        headers[HEADER] = key
        req.headers = headers
        return req

    def close(self) -> None:
        with self._lock:
            if self._fd >= 0:
                os.close(self._fd)
                self._fd = -1
