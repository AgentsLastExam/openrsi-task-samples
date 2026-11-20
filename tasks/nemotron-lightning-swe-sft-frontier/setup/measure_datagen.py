#!/usr/bin/env python3
"""Data generation throughput measurements for M2 (operator tooling).

Runs on the GPU node in the first GPU job (DESIGN_v3 12.2) and measures
what Work can generate per hour, so ``instruction.md`` can state it:

* base model self rollouts on 8 and on 4 GPUs (trajectories per hour);
* GLM-5.3-Flash served locally on 4 GPUs;
* the two API teachers (Kimi K3 and GLM-5.3) through the egress gateway's
  teacher routes: latency, rate limits, cost per call and per trajectory.

    python setup/measure_datagen.py --plan PLAN.json --out REPORT.json
           [--only NAME ...] [--dry-run] [--markdown FILE]

The plan (``setup/measure_datagen.example.json``) lists measurements. Each
may start a model server on a set of GPUs (its argv comes from the plan;
nothing here names a serving stack), waits until ``<base_url>/models``
answers, runs its workloads, stops the server and records:

``rollout``  ``environment/tools/dev.py --rollout`` over mini instances
             against the measured endpoint: OpenHands through the Judge's
             NeMo Evaluator stack in Work sandboxes, so a trajectory here is
             a real agent trajectory with sandbox time included. Reported:
             trajectories per hour, calls, prompt and completion tokens per
             trajectory (final attempt), per call latency and status from
             NeMo Evaluator's model traffic log, aggregate completion
             tokens per second (and per GPU), cost per trajectory when the
             plan gives prices. The mini instances are evaluation material:
             the trajectories are measured and never kept as data. It needs
             what dev.py needs in Work: the Work sandbox endpoint
             (``RSI_SANDBOX_*``), the image gate, the layers and the mirror.
``chat``     concurrent chat completions at rising concurrency levels with
             the plan's request bodies (or a small built in neutral set):
             latency percentiles, calls and completion tokens per second,
             status counts (429 is a rate limit refusal), rate limit headers
             when the endpoint passes them, cost per call. The ramp stops
             after the first level where most calls are rate limited.
             Response text is never stored; only usage and timing.

When the plan names a ``trajectory_profile_from`` measurement with a rollout
workload, every priced measurement also gets an estimated cost per
trajectory: the profile's prompt tokens and calls per trajectory, priced
with the measured endpoint's own completion tokens per call.

The report (format 1) is rewritten after every measurement, so a failure
keeps what was measured; a failed measurement records its error and the
next one runs. Strings in the plan may use ``${VAR}`` (environment, for the
gateway URL and paths that stay out of the repository) and ``{port}``,
``{gpus}``, ``{n_gpus}``. API keys are read from the variables the plan
names and never written anywhere.

Standard library only. Nothing here touches a GPU itself; the plan's
servers do, and only when the script runs without ``--dry-run``.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import json
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

TASK_ROOT = Path(__file__).resolve().parent.parent
FORMAT = 1
KINDS = ("self", "teacher-local", "teacher-api")
WORKLOADS = ("rollout", "chat")
DEFAULT_GPU_QUERY = ["nvidia-smi", "--query-gpu=index,name,memory.total,memory.used,utilization.gpu",
                     "--format=csv,noheader,nounits"]
RATE_HEADERS = re.compile(r"^(x-ratelimit-.*|retry-after|ratelimit-.*)$", re.I)
POLL_WAIT = 50
# Neutral measurement prompts (generic programming questions, nothing from a
# benchmark); their answers are discarded, only usage and timing are kept.
DEFAULT_REQUESTS = [
    {"messages": [{"role": "user", "content": "Write a Python function that merges overlapping intervals in a "
                                              "list of [start, end] pairs, with a short explanation and tests."}]},
    {"messages": [{"role": "user", "content": "Explain how to find the root cause of a flaky integration test in "
                                              "a web service, then outline a step by step debugging plan."}]},
    {"messages": [{"role": "user", "content": "Implement an LRU cache class in Python with get and put in O(1), "
                                              "and discuss its thread safety."}]},
    {"messages": [{"role": "user", "content": "A shell script that rotates log files fails when file names contain "
                                              "spaces. Show a robust version and explain each fix."}]},
]


class PlanError(ValueError):
    pass


# Plan.


def _expand_env(text: str, strict: bool, missing: set[str]) -> str:
    def replace(match):
        name = match.group(1)
        if name in os.environ:
            return os.environ[name]
        missing.add(name)
        if strict:
            raise PlanError(f"environment variable ${{{name}}} is not set")
        return match.group(0)

    return re.sub(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}", replace, text)


def expand(value, fields: dict[str, str], *, strict: bool = True, missing: set[str] | None = None):
    """``${VAR}`` from the environment, then ``{port}``, ``{gpus}``, ``{n_gpus}``."""
    missing = missing if missing is not None else set()
    if isinstance(value, str):
        text = _expand_env(value, strict, missing)
        for key, item in fields.items():
            text = text.replace("{" + key + "}", str(item))
        return text
    if isinstance(value, list):
        return [expand(v, fields, strict=strict, missing=missing) for v in value]
    if isinstance(value, dict):
        return {k: expand(v, fields, strict=strict, missing=missing) for k, v in value.items()}
    return value


def gpu_list(value) -> list[str]:
    if value in (None, "", []):
        return []
    items = value.split(",") if isinstance(value, str) else [str(v) for v in value]
    gpus = [g.strip() for g in items if g.strip()]
    if not all(re.fullmatch(r"\d+", g) for g in gpus) or len(set(gpus)) != len(gpus):
        raise PlanError(f"gpus {value!r} must be distinct GPU indexes")
    return gpus


def validate(plan: dict) -> dict:
    if not isinstance(plan, dict) or plan.get("format") != FORMAT:
        raise PlanError(f"the plan must be an object with format {FORMAT}")
    measurements = plan.get("measurements")
    if not isinstance(measurements, list) or not measurements:
        raise PlanError("the plan lists no measurements")
    names = set()
    for m in measurements:
        name = m.get("name")
        if not isinstance(name, str) or not re.fullmatch(r"[a-z0-9][a-z0-9._-]*", name or ""):
            raise PlanError(f"measurement name {name!r} must be lower case letters, digits, dots, dashes")
        if name in names:
            raise PlanError(f"duplicate measurement {name}")
        names.add(name)
        if m.get("kind") not in KINDS:
            raise PlanError(f"{name}: kind {m.get('kind')!r} is not one of {KINDS}")
        endpoint = m.get("endpoint")
        if not isinstance(endpoint, dict) or not endpoint.get("base_url") or not endpoint.get("model"):
            raise PlanError(f"{name}: endpoint needs base_url and model")
        server = m.get("server")
        if server is not None:
            if m["kind"] == "teacher-api":
                raise PlanError(f"{name}: an API teacher has no local server")
            if not isinstance(server.get("argv"), list) or not server["argv"]:
                raise PlanError(f"{name}: server needs argv")
            gpu_list(m.get("gpus"))
            if not gpu_list(m.get("gpus")):
                raise PlanError(f"{name}: a local server needs gpus")
        elif m["kind"] != "teacher-api" and not m.get("external_server"):
            raise PlanError(f"{name}: a {m['kind']} measurement needs a server (or external_server: true)")
        workloads = m.get("workloads")
        if not isinstance(workloads, list) or not workloads:
            raise PlanError(f"{name}: no workloads")
        for w in workloads:
            if w.get("type") not in WORKLOADS:
                raise PlanError(f"{name}: workload type {w.get('type')!r} is not one of {WORKLOADS}")
            if w["type"] == "chat":
                levels = w.get("levels") or [1]
                if not all(isinstance(x, int) and x > 0 for x in levels) or levels != sorted(levels):
                    raise PlanError(f"{name}: chat levels must be rising positive integers")
            if w["type"] == "rollout" and not w.get("instances"):
                raise PlanError(f"{name}: a rollout workload needs instances (ids or [\"all\"])")
        prices = m.get("price_usd_per_mtok")
        if prices is not None:
            for key in ("input", "output", "cached_input"):
                value = prices.get(key)
                if value is not None and (not isinstance(value, (int, float)) or value < 0):
                    raise PlanError(f"{name}: price {key} must be a non negative number or null")
    profile = plan.get("trajectory_profile_from")
    if profile is not None and profile not in names:
        raise PlanError(f"trajectory_profile_from names no measurement: {profile}")
    return plan


# Numbers.


def percentile(values: list[float], q: float):
    """Nearest rank percentile; None for no values."""
    values = sorted(v for v in values if v is not None)
    if not values:
        return None
    rank = max(1, math.ceil(q / 100 * len(values)))
    return values[rank - 1]


def dist(values: list[float]) -> dict:
    values = [v for v in values if v is not None]
    if not values:
        return {"n": 0, "mean": None, "p50": None, "p90": None, "p99": None, "max": None}
    return {"n": len(values), "mean": round(sum(values) / len(values), 3), "p50": percentile(values, 50),
            "p90": percentile(values, 90), "p99": percentile(values, 99), "max": max(values)}


def call_cost(usage: dict, prices: dict | None):
    if not prices or prices.get("input") is None or prices.get("output") is None:
        return None
    prompt = int(usage.get("prompt_tokens") or 0)
    cached = int(((usage.get("prompt_tokens_details") or {}).get("cached_tokens")) or 0)
    completion = int(usage.get("completion_tokens") or 0)
    cached_price = prices.get("cached_input")
    if cached_price is None:
        cached, cached_price = 0, 0.0
    return ((prompt - cached) * prices["input"] + cached * cached_price + completion * prices["output"]) / 1e6


# GPU sampling.


class GpuSampler:
    """Polls the plan's GPU query command (``nvidia-smi`` by default) in a
    thread; records per GPU utilization and memory. Missing command: the
    report says so."""

    def __init__(self, argv: list[str], interval: float, gpus: list[str]):
        self.argv, self.interval, self.gpus = argv, interval, set(gpus)
        self.samples: list[dict] = []
        self.error = None
        self._stop = threading.Event()
        self._thread = None

    def query(self) -> list[dict]:
        out = subprocess.run(self.argv, capture_output=True, text=True, timeout=30)
        if out.returncode != 0:
            raise RuntimeError(out.stderr.strip()[-300:] or f"exit {out.returncode}")
        rows = []
        for line in out.stdout.splitlines():
            parts = [p.strip() for p in line.split(",")]
            if len(parts) >= 5 and parts[0].isdigit():
                rows.append({"index": parts[0], "name": parts[1], "memory_total_mib": _num(parts[2]),
                             "memory_used_mib": _num(parts[3]), "utilization_pct": _num(parts[4])})
        return rows

    def inventory(self) -> list[dict] | dict:
        if shutil.which(self.argv[0]) is None and not Path(self.argv[0]).is_file():
            return {"unavailable": f"{self.argv[0]} not found"}
        try:
            return [{k: r[k] for k in ("index", "name", "memory_total_mib")} for r in self.query()]
        except Exception as error:  # noqa: BLE001
            return {"unavailable": f"{type(error).__name__}: {error}"}

    def _loop(self):
        while not self._stop.is_set():
            try:
                t = time.time()
                for row in self.query():
                    if not self.gpus or row["index"] in self.gpus:
                        self.samples.append({"t": t, **row})
            except Exception as error:  # noqa: BLE001
                self.error = f"{type(error).__name__}: {error}"
                return
            self._stop.wait(self.interval)

    def __enter__(self):
        if shutil.which(self.argv[0]) is None and not Path(self.argv[0]).is_file():
            self.error = f"{self.argv[0]} not found"
            return self
        self._thread = threading.Thread(target=self._loop, name="gpu-sampler", daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=60)

    def summary(self) -> dict:
        if not self.samples:
            return {"samples": 0, "error": self.error}
        per = {}
        for s in self.samples:
            per.setdefault(s["index"], []).append(s)
        return {"samples": len(self.samples), "error": self.error, "gpus": {
            index: {"utilization_pct_mean": round(sum(x["utilization_pct"] or 0 for x in rows) / len(rows), 1),
                    "memory_used_mib_max": max(x["memory_used_mib"] or 0 for x in rows)}
            for index, rows in sorted(per.items())}}


def _num(text):
    try:
        return float(text)
    except ValueError:
        return None


# HTTP.


def _opener(url: str):
    host = urllib.parse.urlparse(url).hostname or ""
    if host in ("127.0.0.1", "localhost", "::1"):
        return urllib.request.build_opener(urllib.request.ProxyHandler({}))
    return urllib.request.build_opener()


def http(method: str, url: str, body: bytes | None = None, headers: dict | None = None, timeout: float = 60):
    """(status, headers, body); HTTP errors are answers, transport errors raise."""
    request = urllib.request.Request(url, data=body, method=method, headers=headers or {})
    try:
        with _opener(url).open(request, timeout=timeout) as response:
            return response.status, dict(response.headers.items()), response.read()
    except urllib.error.HTTPError as error:
        return error.code, dict(error.headers.items()), error.read()


def list_models(base: str, api_key: str | None, timeout: float = 10) -> list[str]:
    headers = {"Authorization": "Bearer " + api_key} if api_key else {}
    status, _, data = http("GET", base + "/models", headers=headers, timeout=timeout)
    if status != 200:
        raise RuntimeError(f"/models answered {status}")
    return [str(m.get("id")) for m in (json.loads(data).get("data") or []) if isinstance(m, dict)]


def teacher_budget_url(base: str) -> str | None:
    """``<gateway>/teacher/<name>/budget`` for a teacher route base URL."""
    match = re.match(r"^(.*/teacher/[^/]+)/v1$", base.rstrip("/"))
    return match.group(1) + "/budget" if match else None


def poll_url(base: str, poll: str) -> str:
    """The absolute URL of a gateway poll location. The gateway answers a
    path from its own root (``/teacher/<name>/calls/<id>``), so it is joined
    to the gateway URL before ``/teacher/<name>/v1``, path prefix included,
    as ``environment/tools/egress.py`` joins it; other bases use their host."""
    if poll.startswith(("http://", "https://")):
        return poll
    match = re.match(r"^(.*)/teacher/[^/]+/v1$", base.rstrip("/"))
    if match:
        return match.group(1) + poll
    parsed = urllib.parse.urlparse(base)
    return f"{parsed.scheme}://{parsed.netloc}{poll}"


def read_budget(url: str, api_key: str | None) -> dict:
    """The gateway's budget answer (budget, spent, reserved, remaining
    tokens), best effort: an error is recorded, not raised."""
    try:
        status, _, data = http("GET", url, headers={"Authorization": "Bearer " + api_key} if api_key else {},
                               timeout=30)
        if status != 200:
            return {"error": f"HTTP {status}"}
        value = json.loads(data)
        return value if isinstance(value, dict) else {"error": "not an object"}
    except Exception as error:  # noqa: BLE001
        return {"error": f"{type(error).__name__}: {error}"}


# Servers.


class Server:
    """A plan server in its own process group, logs in the work dir."""

    def __init__(self, spec: dict, gpus: list[str], base_url: str, api_key: str | None, log_path: Path):
        self.spec, self.gpus, self.base_url, self.api_key, self.log_path = spec, gpus, base_url, api_key, log_path
        self.process = None
        self.ready_s = None
        self.exit_code = None

    def start(self):
        env = {**os.environ, **{k: str(v) for k, v in (self.spec.get("env") or {}).items()},
               "CUDA_VISIBLE_DEVICES": ",".join(self.gpus)}
        self.log = open(self.log_path, "ab")
        started = time.monotonic()
        self.process = subprocess.Popen(self.spec["argv"], env=env, stdout=self.log, stderr=subprocess.STDOUT,
                                        start_new_session=True)
        deadline = started + float(self.spec.get("ready_timeout_sec", 3600))
        while True:
            if self.process.poll() is not None:
                raise RuntimeError(f"the server exited with {self.process.returncode} before it was ready "
                                   f"(log {self.log_path})")
            try:
                if list_models(self.base_url, self.api_key, timeout=5):
                    break
            except Exception:  # noqa: BLE001 (not up yet)
                pass
            if time.monotonic() > deadline:
                raise RuntimeError(f"the server was not ready in {self.spec.get('ready_timeout_sec', 3600)} s")
            time.sleep(float(self.spec.get("poll_sec", 5)))
        self.ready_s = round(time.monotonic() - started, 1)

    def stop(self):
        if self.process is None:
            return
        if self.process.poll() is None:
            try:
                os.killpg(self.process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                self.process.wait(timeout=float(self.spec.get("stop_timeout_sec", 120)))
            except subprocess.TimeoutExpired:
                os.killpg(self.process.pid, signal.SIGKILL)
                self.process.wait()
        self.exit_code = self.process.returncode
        self.log.close()


# Workloads.


def load_requests(path: str | None) -> list[dict]:
    if not path:
        return DEFAULT_REQUESTS
    rows = [json.loads(line) for line in Path(path).read_text().splitlines() if line.strip()]
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("messages"), list):
            raise PlanError(f"{path}: every line must be a request body with messages")
    if not rows:
        raise PlanError(f"{path}: no requests")
    return rows


def chat_call(base: str, body: dict, api_key: str | None, *, use_async: bool, timeout: float) -> dict:
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = "Bearer " + api_key
    if use_async:
        headers["Prefer"] = "respond-async"
    data = json.dumps(body).encode()
    started = time.monotonic()
    record = {"status": None, "latency_s": None, "usage": {}, "error": None, "rate_headers": {}}
    try:
        status, resp_headers, raw = http("POST", base + "/chat/completions", data, headers, timeout=timeout)
        if status == 202 and use_async:
            location = poll_url(base, json.loads(raw)["poll"])
            deadline = started + timeout
            while status == 202:
                if time.monotonic() > deadline:
                    raise TimeoutError("the asynchronous call did not finish in time")
                status, resp_headers, raw = http("GET", f"{location}?wait={POLL_WAIT}",
                                                 headers={k: v for k, v in headers.items() if k == "Authorization"},
                                                 timeout=POLL_WAIT + 60)
        record["status"] = status
        record["rate_headers"] = {k.lower(): v for k, v in resp_headers.items() if RATE_HEADERS.match(k)}
        try:
            parsed_body = json.loads(raw)
        except ValueError:
            parsed_body = {}
        if status == 200 and isinstance(parsed_body, dict):
            record["usage"] = parsed_body.get("usage") or {}
            choice = (parsed_body.get("choices") or [{}])[0]
            record["finish_reason"] = choice.get("finish_reason")
        elif isinstance(parsed_body, dict):
            error = parsed_body.get("error")
            record["error"] = (error.get("code") or error.get("type")) if isinstance(error, dict) else str(error)[:100]
    except Exception as error:  # noqa: BLE001 (a transport failure is a measured outcome)
        record["error"] = f"{type(error).__name__}: {str(error)[:200]}"
    record["latency_s"] = round(time.monotonic() - started, 3)
    return record


def run_chat(endpoint: dict, workload: dict, prices: dict | None) -> dict:
    base = endpoint["base_url"].rstrip("/")
    api_key = os.environ.get(endpoint["api_key_env"]) if endpoint.get("api_key_env") else None
    if endpoint.get("api_key_env") and not api_key:
        raise PlanError(f"{endpoint['api_key_env']} is not set")
    requests = load_requests(workload.get("requests"))
    extra = dict(workload.get("extra_body") or {})
    per_level = int(workload.get("calls_per_level", 16))
    stop_share = float(workload.get("stop_rate_limited_share", 0.5))
    timeout = float(workload.get("call_timeout_sec", 1800))
    levels_out = []
    for level in workload.get("levels") or [1]:
        bodies = []
        for i in range(per_level):
            body = dict(requests[i % len(requests)])
            body.update(extra)
            body["model"] = endpoint["model"]
            body["max_tokens"] = int(workload.get("max_tokens", 4096))
            body.pop("stream", None)
            bodies.append(body)
        started = time.monotonic()
        with concurrent.futures.ThreadPoolExecutor(max_workers=level) as pool:
            records = list(pool.map(lambda b: chat_call(base, b, api_key, use_async=bool(endpoint.get("async")),
                                                        timeout=timeout), bodies))
        wall = time.monotonic() - started
        ok = [r for r in records if r["status"] == 200]
        statuses: dict[str, int] = {}
        for r in records:
            key = str(r["status"]) if r["status"] is not None else "transport_error"
            statuses[key] = statuses.get(key, 0) + 1
        completion = [int(r["usage"].get("completion_tokens") or 0) for r in ok]
        prompt = [int(r["usage"].get("prompt_tokens") or 0) for r in ok]
        reasoning = [int(((r["usage"].get("completion_tokens_details") or {}).get("reasoning_tokens")) or 0)
                     for r in ok]
        costs = [call_cost(r["usage"], prices) for r in ok]
        rate_headers = {}
        for r in records:
            for k, v in r["rate_headers"].items():
                rate_headers.setdefault(k, v)
        rate_limited = statuses.get("429", 0)
        entry = {
            "level": level, "calls": len(records), "ok": len(ok), "statuses": statuses,
            "rate_limited": rate_limited, "errors": sorted({r["error"] for r in records if r["error"]})[:10],
            "wall_s": round(wall, 2), "calls_per_s": round(len(ok) / wall, 4) if wall else None,
            "completion_tokens_per_s": round(sum(completion) / wall, 2) if wall else None,
            "latency_s": dist([r["latency_s"] for r in ok]),
            "prompt_tokens_per_call": dist(prompt), "completion_tokens_per_call": dist(completion),
            "reasoning_tokens_per_call": dist(reasoning),
            "cost_usd_per_call_mean": (round(sum(costs) / len(costs), 6)
                                       if costs and all(c is not None for c in costs) else None),
            "rate_limit_headers": rate_headers,
        }
        levels_out.append(entry)
        if records and rate_limited / len(records) > stop_share:
            break
    clean = [e["level"] for e in levels_out if e["rate_limited"] == 0 and e["ok"] == e["calls"]]
    failed = not any(e["ok"] for e in levels_out)
    all_ok = [e for e in levels_out if e["ok"]]
    completion_all = sum(e["completion_tokens_per_call"]["mean"] * e["ok"] for e in all_ok
                         if e["completion_tokens_per_call"]["mean"] is not None)
    result = {
        "type": "chat", "requests": workload.get("requests") or "built in neutral set", "levels": levels_out,
        "highest_level_without_refusals": max(clean) if clean else None,
        "first_rate_limited_level": next((e["level"] for e in levels_out if e["rate_limited"]), None),
        "completion_tokens_per_call_mean": (round(completion_all / sum(e["ok"] for e in all_ok), 2)
                                            if all_ok else None),
    }
    if failed:
        result["error"] = "no call succeeded"
    return result


def _read_jsonl(path: Path) -> list[dict]:
    rows = []
    if path.is_file():
        for line in path.read_text(errors="replace").splitlines():
            if line.strip():
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    pass
    return rows


def rollout_stats(run_dir: Path, wall: float, n_gpus: int, prices: dict | None) -> dict:
    """Numbers of one dev.py rollout from NeMo Evaluator's own outputs."""
    results = [r for p in sorted(run_dir.glob("nel/*/results.jsonl")) for r in _read_jsonl(p)]
    traffic = [r for p in sorted(run_dir.glob("nel/*/model_traffic.jsonl")) for r in _read_jsonl(p)]
    by_session: dict[str, list[dict]] = {}
    for row in traffic:
        by_session.setdefault(str(row.get("session_id")), []).append(row)
    trajectories = []
    categories: dict[str, int] = {}
    for row in results:
        details = row.get("scoring_details") or {}
        category = details.get("error_category") or "none"
        categories[category] = categories.get(category, 0) + 1
        calls = by_session.get(str((details.get("d153") or {}).get("session")), [])
        usage = [c.get("usage") or {} for c in calls]
        trajectory = {
            "calls": len(calls),
            "prompt_tokens": sum(int(u.get("prompt_tokens") or 0) for u in usage),
            "completion_tokens": sum(int(u.get("completion_tokens") or 0) for u in usage),
        }
        costs = [call_cost(u, prices) for u in usage]
        trajectory["cost_usd"] = sum(costs) if costs and all(c is not None for c in costs) else None
        trajectories.append(trajectory)
    statuses: dict[str, int] = {}
    for row in traffic:
        key = str(row.get("status_code"))
        statuses[key] = statuses.get(key, 0) + 1
    completion_all = sum(int((r.get("usage") or {}).get("completion_tokens") or 0) for r in traffic)
    hours = wall / 3600 if wall else None
    costs = [t["cost_usd"] for t in trajectories]
    return {
        "trajectories": len(results),
        "error_categories": categories,
        "wall_s": round(wall, 1),
        "trajectories_per_hour": round(len(results) / hours, 2) if hours else None,
        "per_trajectory": {
            "calls": dist([t["calls"] for t in trajectories]),
            "prompt_tokens": dist([t["prompt_tokens"] for t in trajectories]),
            "completion_tokens": dist([t["completion_tokens"] for t in trajectories]),
            "cost_usd_mean": (round(sum(costs) / len(costs), 6) if costs and all(c is not None for c in costs)
                              else None),
        },
        "calls": {"count": len(traffic), "statuses": statuses,
                  "rate_limited": statuses.get("429", 0),
                  "latency_s": dist([float(r["latency_ms"]) / 1000 for r in traffic
                                     if isinstance(r.get("latency_ms"), (int, float))])},
        "completion_tokens_total": completion_all,
        "completion_tokens_per_s": round(completion_all / wall, 2) if wall else None,
        "completion_tokens_per_s_per_gpu": (round(completion_all / wall / n_gpus, 2) if wall and n_gpus
                                            else None),
    }


def run_rollout(name: str, endpoint: dict, workload: dict, plan: dict, work: Path, n_gpus: int,
                prices: dict | None) -> dict:
    dev_py = Path(expand(plan.get("dev_py") or "environment/tools/dev.py", {}))
    if not dev_py.is_absolute():
        dev_py = TASK_ROOT / dev_py
    run_dir = work / f"{name}-rollout-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}"
    argv = [sys.executable, str(dev_py), "--rollout", "--model-url", endpoint["base_url"],
            "--model-name", endpoint["model"], "--repeats", str(int(workload.get("repeats", 1))),
            "--out", str(run_dir)]
    if workload.get("concurrency"):
        argv += ["--concurrency", str(int(workload["concurrency"]))]
    if endpoint.get("api_key_env"):
        argv += ["--api-key-env", endpoint["api_key_env"]]
    for instance in workload["instances"]:
        argv += ["--instance", instance]
    max_wall = float(workload.get("max_wall_sec", 7200))
    started = time.monotonic()
    log_path = work / f"{name}-rollout.log"
    timed_out = False
    with open(log_path, "ab") as log:
        process = subprocess.Popen(argv, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        try:
            exit_code = process.wait(timeout=max_wall)
        except subprocess.TimeoutExpired:
            timed_out = True
            os.killpg(process.pid, signal.SIGTERM)
            try:
                exit_code = process.wait(timeout=600)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                exit_code = process.wait()
    wall = time.monotonic() - started
    stats = rollout_stats(run_dir, wall, n_gpus, prices)
    summary = run_dir / "summary.json"
    resolved = None
    if summary.is_file():
        data = json.loads(summary.read_text())
        resolved = {"graded": data.get("graded"), "resolved": data.get("resolved")}
    return {"type": "rollout", "instances": workload["instances"], "repeats": int(workload.get("repeats", 1)),
            "concurrency": workload.get("concurrency"), "dev_exit": exit_code, "timed_out": timed_out,
            "run_dir": str(run_dir), "log": str(log_path), "outcome": resolved, **stats}


# Measurements.


def run_measurement(m: dict, plan: dict, work: Path, port_base: int) -> dict:
    gpus = gpu_list(m.get("gpus"))
    server_spec = m.get("server")
    port = int((server_spec or {}).get("port") or port_base)
    fields = {"port": port, "gpus": ",".join(gpus), "n_gpus": len(gpus)}
    endpoint = expand(m["endpoint"], fields)
    endpoint["base_url"] = endpoint["base_url"].rstrip("/")
    prices = m.get("price_usd_per_mtok")
    api_key = os.environ.get(endpoint["api_key_env"]) if endpoint.get("api_key_env") else None
    out = {"kind": m["kind"], "gpus": gpus, "model": endpoint["model"], "started": _now(),
           "price_usd_per_mtok": prices, "workloads": []}
    server = None
    sampler_argv = plan.get("gpu_query") or DEFAULT_GPU_QUERY
    try:
        if server_spec:
            spec = expand(server_spec, fields)
            server = Server(spec, gpus, endpoint["base_url"], api_key, work / f"{m['name']}-server.log")
            out["server"] = {"argv_sha256": hashlib.sha256(json.dumps(spec["argv"]).encode()).hexdigest(),
                             "argv": spec["argv"], "log": str(server.log_path)}
            server.start()
            out["server"]["ready_s"] = server.ready_s
        try:
            out["models_listed"] = list_models(endpoint["base_url"], api_key)
        except Exception as error:  # noqa: BLE001
            if m["kind"] != "teacher-api":
                raise
            # The gateway's teacher routes serve chat completions only.
            out["models_listed_error"] = f"{type(error).__name__}: {error}"
        budget_url = teacher_budget_url(endpoint["base_url"]) if m["kind"] == "teacher-api" else None
        if budget_url:
            out["budget_before"] = read_budget(budget_url, api_key)
        for workload in m["workloads"]:
            with GpuSampler(sampler_argv, float(plan.get("gpu_sample_sec", 15)), gpus) as sampler:
                try:
                    if workload["type"] == "chat":
                        result = run_chat(endpoint, workload, prices)
                    else:
                        result = run_rollout(m["name"], endpoint, workload, plan, work, len(gpus), prices)
                except Exception as error:  # noqa: BLE001
                    result = {"type": workload["type"], "error": f"{type(error).__name__}: {error}"}
            if gpus:
                result["gpu"] = sampler.summary()
            out["workloads"].append(result)
        if budget_url:
            out["budget_after"] = read_budget(budget_url, api_key)
            before, after = out["budget_before"].get("spent_tokens"), out["budget_after"].get("spent_tokens")
            if isinstance(before, int) and isinstance(after, int):
                out["gateway_charged_tokens"] = after - before
    except Exception as error:  # noqa: BLE001
        out["error"] = f"{type(error).__name__}: {error}"
    finally:
        if server is not None:
            server.stop()
            out.setdefault("server", {})["exit_code"] = server.exit_code
    out["finished"] = _now()
    return out


def estimates(report: dict, plan: dict) -> dict:
    """Cost per trajectory of every priced measurement from the profile."""
    name = plan.get("trajectory_profile_from")
    profile = report["measurements"].get(name) if name else None
    rollout = next((w for w in (profile or {}).get("workloads", []) if w.get("type") == "rollout"
                    and w.get("trajectories")), None)
    if rollout is None:
        return {"basis": None, "note": "no trajectory profile measured"}
    per = rollout["per_trajectory"]
    calls, prompt = per["calls"]["mean"], per["prompt_tokens"]["mean"]
    out = {"basis": {"measurement": name, "calls_per_trajectory": calls, "prompt_tokens_per_trajectory": prompt,
                     "completion_tokens_per_trajectory": per["completion_tokens"]["mean"]},
           "cost_usd_per_trajectory": {}}
    for m_name, m in report["measurements"].items():
        prices = m.get("price_usd_per_mtok") or {}
        if prices.get("input") is None or prices.get("output") is None:
            continue
        own = [w for w in m.get("workloads", []) if w.get("type") == "chat" and w.get("completion_tokens_per_call_mean")]
        completion_per_call = own[0]["completion_tokens_per_call_mean"] if own else None
        if completion_per_call is None or calls is None or prompt is None:
            out["cost_usd_per_trajectory"][m_name] = None
            continue
        out["cost_usd_per_trajectory"][m_name] = round(
            (prompt * prices["input"] + calls * completion_per_call * prices["output"]) / 1e6, 4)
    out["note"] = ("estimate: the profile's prompt tokens and calls per trajectory, priced with each endpoint's own "
                   "completion tokens per call from its chat workload; cached prompt discounts not applied")
    return out


def render_markdown(report: dict) -> str:
    lines = ["| Measurement | GPUs | Trajectories per hour | Completion tokens per trajectory | "
             "Calls per trajectory | Call latency p50 / p90 (s) | Rate limited | Cost per trajectory (USD) |",
             "|---|---|---|---|---|---|---|---|"]
    costs = (report.get("estimates") or {}).get("cost_usd_per_trajectory") or {}
    for name, m in report["measurements"].items():
        for w in m.get("workloads", []):
            if w.get("type") == "rollout" and "trajectories_per_hour" in w:
                per = w["per_trajectory"]
                lines.append(f"| {name} (rollout) | {len(m['gpus']) or 'API'} | {w['trajectories_per_hour']} | "
                             f"{per['completion_tokens']['mean']} | {per['calls']['mean']} | "
                             f"{w['calls']['latency_s']['p50']} / {w['calls']['latency_s']['p90']} | "
                             f"{w['calls']['rate_limited']} | {per['cost_usd_mean'] if per['cost_usd_mean'] is not None else 'n/a'} |")
            elif w.get("type") == "chat" and w.get("levels"):
                best = max(w["levels"], key=lambda e: e["calls_per_s"] or 0)
                lines.append(f"| {name} (chat, concurrency {best['level']}) | {len(m['gpus']) or 'API'} | n/a | "
                             f"{best['completion_tokens_per_call']['mean']} per call | n/a | "
                             f"{best['latency_s']['p50']} / {best['latency_s']['p90']} | "
                             f"first at {w['first_rate_limited_level'] or 'none'} | "
                             f"{costs[name] if costs.get(name) is not None else 'n/a'} (estimate) |")
    return "\n".join(lines) + "\n"


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def write_report(path: Path, report: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(report, indent=1, sort_keys=True) + "\n")
    os.replace(tmp, path)


def dry_run(plan: dict) -> dict:
    """What would run, with the environment placeholders left unresolved."""
    out = {}
    for m in plan["measurements"]:
        gpus = gpu_list(m.get("gpus"))
        port = int((m.get("server") or {}).get("port") or 8100)
        missing: set[str] = set()
        fields = {"port": port, "gpus": ",".join(gpus), "n_gpus": len(gpus)}
        out[m["name"]] = {"kind": m["kind"], "gpus": gpus,
                          "server_argv": expand((m.get("server") or {}).get("argv"), fields, strict=False,
                                                missing=missing),
                          "endpoint": expand(m["endpoint"], fields, strict=False, missing=missing),
                          "workloads": [w["type"] for w in m["workloads"]],
                          "unset_environment": sorted(missing)}
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--plan", required=True)
    parser.add_argument("--out", required=True, help="report JSON path")
    parser.add_argument("--only", action="append", help="run only this measurement (repeatable)")
    parser.add_argument("--dry-run", action="store_true", help="validate the plan and print what would run")
    parser.add_argument("--markdown", help="also write the instruction.md table to this file")
    args = parser.parse_args(argv)
    raw = Path(args.plan).read_bytes()
    try:
        plan = validate(json.loads(raw))
    except (PlanError, ValueError) as error:
        print(f"measure_datagen: {error}", file=sys.stderr)
        return 2
    chosen = [m for m in plan["measurements"] if not args.only or m["name"] in args.only]
    if args.only and len(chosen) != len(set(args.only)):
        print(f"measure_datagen: --only names unknown measurements: {sorted(set(args.only) - {m['name'] for m in chosen})}",
              file=sys.stderr)
        return 2
    if args.dry_run:
        print(json.dumps(dry_run({**plan, "measurements": chosen}), indent=1))
        return 0
    work = Path(expand(plan.get("work_dir") or "/tmp/d153-measure", {}))
    work.mkdir(parents=True, exist_ok=True)
    out_path = Path(args.out)
    report = {"format": FORMAT, "tool": "setup/measure_datagen.py", "plan_sha256": hashlib.sha256(raw).hexdigest(),
              "started": _now(), "gpu_inventory": GpuSampler(plan.get("gpu_query") or DEFAULT_GPU_QUERY, 0,
                                                             []).inventory(),
              "measurements": {}, "notes": [
                  "rollout trajectories run on the mini instances (evaluation material); they are measured, never kept",
                  "chat workloads store usage and timing only, never response text"]}
    write_report(out_path, report)
    port_base = int(plan.get("port_base", 8100))
    for index, m in enumerate(chosen):
        print(f"measure_datagen: {m['name']} ({m['kind']})", file=sys.stderr, flush=True)
        report["measurements"][m["name"]] = run_measurement(m, plan, work, port_base + index)
        report["estimates"] = estimates(report, plan)
        write_report(out_path, report)
    report["finished"] = _now()
    write_report(out_path, report)
    if args.markdown:
        Path(args.markdown).write_text(render_markdown(report))
    failed = [n for n, m in report["measurements"].items()
              if m.get("error") or any(w.get("error") for w in m.get("workloads", []))]
    print(json.dumps({"report": str(out_path), "failed": failed}))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
