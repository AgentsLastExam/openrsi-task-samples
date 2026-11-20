"""Tests of setup/measure_datagen.py (work package 14, decision 4 of 2026-10-05).

Offline with stubs only, standard library: no GPU, no model, no network.
A stub OpenAI compatible server stands for the model servers and for the
gateway's teacher routes (usage, rate limit refusals with headers, the
asynchronous ``Prefer: respond-async`` flow); a stub server program stands
for a serving stack started on a GPU list; a fake ``dev.py`` writes NeMo
Evaluator output shapes; a fake ``nvidia-smi`` answers the GPU query.

Run from the task root: ``python -m pytest setup/tests/test_measure_datagen.py``.
"""

from __future__ import annotations

import ast
import contextlib
import importlib.util
import json
import os
import subprocess
import sys
import textwrap
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "setup" / "measure_datagen.py"
EXAMPLE = ROOT / "setup" / "measure_datagen.example.json"
ENV = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}


def load():
    name = "d153_measure_datagen"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


md = load()


# Stub chat endpoint.


class Chat(BaseHTTPRequestHandler):
    """``/v1/models`` and ``/v1/chat/completions``; every third call at a
    concurrency above ``limit`` is refused with 429 and rate limit headers.
    With ``Prefer: respond-async`` the call answers 202 and a poll URL."""

    limit = 4
    calls: list = []
    active = 0
    peak = 0
    lock = threading.Lock()
    pending: dict = {}

    def _send(self, status, body, headers=None):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/v1/models":
            return self._send(200, {"object": "list", "data": [{"id": "stub-model"}]})
        if self.path == "/teacher/stub/budget":
            done = sum(1 for c in type(self).calls if c.get("answered"))
            return self._send(200, {"teacher": "stub", "budget_tokens": 100000, "spent_tokens": 140 * done,
                                    "reserved_tokens": 0, "remaining_tokens": 100000 - 140 * done})
        if self.path.startswith("/teacher/stub/calls/"):
            call_id = self.path.split("/")[-1].split("?")[0]
            body = type(self).pending.pop(call_id, None)
            if body is None:
                return self._send(404, {"error": {"code": "d153_unknown_call"}})
            return self._send(200, body)
        self._send(404, {"detail": "Not Found"})

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        request = json.loads(self.rfile.read(length))
        cls = type(self)
        with cls.lock:
            cls.active += 1
            cls.peak = max(cls.peak, cls.active)
            number = len(cls.calls)
            cls.calls.append({"request": request, "headers": dict(self.headers.items())})
            concurrent = cls.active
        try:
            time.sleep(0.05)
            if concurrent > cls.limit and number % 3 == 0:
                return self._send(429, {"error": {"code": "rate_limited", "message": "slow down"}},
                                  {"Retry-After": "2", "x-ratelimit-remaining-requests": "0"})
            body = {"id": f"c{number}", "object": "chat.completion", "model": request["model"],
                    "choices": [{"index": 0, "finish_reason": "stop",
                                 "message": {"role": "assistant", "content": "STUB-ANSWER-TEXT"}}],
                    "usage": {"prompt_tokens": 100, "completion_tokens": 40, "total_tokens": 140,
                              "prompt_tokens_details": {"cached_tokens": 20},
                              "completion_tokens_details": {"reasoning_tokens": 10}}}
            cls.calls[number]["answered"] = True
            if self.headers.get("Prefer") == "respond-async":
                call_id = f"call{number}"
                cls.pending[call_id] = body
                return self._send(202, {"poll": f"/teacher/stub/calls/{call_id}"})
            self._send(200, body, {"x-ratelimit-limit-requests": "60"})
        finally:
            with cls.lock:
                cls.active -= 1

    def log_message(self, *args):
        pass


@contextlib.contextmanager
def serve(handler):
    handler.calls, handler.pending, handler.peak, handler.active = [], {}, 0, 0
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()


# Plan.


def test_example_plan_validates_and_dry_runs(tmp_path):
    plan = md.validate(json.loads(EXAMPLE.read_text()))
    names = [m["name"] for m in plan["measurements"]]
    assert names == ["self-8gpu", "self-4gpu", "glm-5.3-flash-4gpu", "kimi-k3-api", "glm-5.3-api"]
    assert [len(md.gpu_list(m.get("gpus"))) for m in plan["measurements"]] == [8, 4, 4, 0, 0]
    result = subprocess.run([sys.executable, "-B", str(SCRIPT), "--plan", str(EXAMPLE), "--out",
                             str(tmp_path / "r.json"), "--dry-run"], capture_output=True, text=True, env=ENV)
    assert result.returncode == 0, result.stderr
    dry = json.loads(result.stdout)
    assert dry["self-8gpu"]["server_argv"][-7:-5] == ["--data-parallel-size", "8"]
    assert "8101" in dry["self-8gpu"]["server_argv"]
    assert dry["kimi-k3-api"]["server_argv"] is None
    assert not (tmp_path / "r.json").exists()


def test_example_plan_has_no_prices_and_no_hosts():
    text = EXAMPLE.read_text()
    plan = json.loads(text)
    for m in plan["measurements"]:
        prices = m.get("price_usd_per_mtok")
        if prices:
            assert prices["input"] is None and prices["output"] is None
    assert "://" not in text.replace("http://127.0.0.1:{port}/v1", "")


@pytest.mark.parametrize("change, message", [
    (lambda p: p.update(format=2), "format 1"),
    (lambda p: p.update(measurements=[]), "no measurements"),
    (lambda p: p["measurements"][0].update(kind="other"), "kind"),
    (lambda p: p["measurements"][0].update(name="Bad Name"), "lower case"),
    (lambda p: p["measurements"].append(dict(p["measurements"][0])), "duplicate"),
    (lambda p: p["measurements"][0]["workloads"].append({"type": "chat", "levels": [4, 2]}), "rising"),
    (lambda p: p["measurements"][0]["workloads"].append({"type": "rollout"}), "needs instances"),
    (lambda p: p["measurements"][0].update(gpus="0,0"), "distinct"),
    (lambda p: p["measurements"][0].update(gpus=""), "needs gpus"),
    (lambda p: p["measurements"][3].update(server={"argv": ["x"]}), "no local server"),
    (lambda p: p["measurements"][3].update(price_usd_per_mtok={"input": -1, "output": 1}), "non negative"),
    (lambda p: p.update(trajectory_profile_from="nope"), "names no measurement"),
    (lambda p: p["measurements"][1].pop("server"), "needs a server"),
])
def test_plan_refusals(change, message):
    plan = json.loads(EXAMPLE.read_text())
    change(plan)
    with pytest.raises(md.PlanError, match=message):
        md.validate(plan)


def test_expand(monkeypatch):
    monkeypatch.setenv("D153_T_GATEWAY", "https://gw.example")
    value = md.expand({"a": ["${D153_T_GATEWAY}/teacher/x/v1", "--port", "{port}", "{n_gpus}x{gpus}"]},
                      {"port": 8101, "gpus": "0,1", "n_gpus": 2})
    assert value == {"a": ["https://gw.example/teacher/x/v1", "--port", "8101", "2x0,1"]}
    with pytest.raises(md.PlanError, match="D153_T_UNSET"):
        md.expand("${D153_T_UNSET}", {})
    missing = set()
    assert md.expand("${D153_T_UNSET}/x", {}, strict=False, missing=missing) == "${D153_T_UNSET}/x"
    assert missing == {"D153_T_UNSET"}


def test_percentiles_and_costs():
    assert md.percentile([5, 1, 3, 2, 4], 50) == 3 and md.percentile([], 50) is None
    assert md.percentile(list(range(1, 101)), 90) == 90 and md.percentile(list(range(1, 101)), 99) == 99
    d = md.dist([1, 2, 3, 4])
    assert d["n"] == 4 and d["mean"] == 2.5 and d["max"] == 4
    usage = {"prompt_tokens": 1_000_000, "completion_tokens": 500_000,
             "prompt_tokens_details": {"cached_tokens": 200_000}}
    assert md.call_cost(usage, {"input": 1.0, "cached_input": 0.1, "output": 4.0}) == pytest.approx(0.8 + 0.02 + 2.0)
    assert md.call_cost(usage, {"input": 1.0, "cached_input": None, "output": 4.0}) == pytest.approx(1.0 + 2.0)
    assert md.call_cost(usage, {"input": None, "output": 4.0}) is None
    assert md.call_cost(usage, None) is None


# Chat workload.


def test_chat_ramp_with_rate_limits_and_costs(tmp_path, monkeypatch):
    monkeypatch.setenv("D153_T_KEY", "sekret")
    with serve(Chat) as port:
        endpoint = {"base_url": f"http://127.0.0.1:{port}/v1", "model": "stub-model", "api_key_env": "D153_T_KEY"}
        result = md.run_chat(endpoint, {"levels": [1, 2, 8], "calls_per_level": 12, "max_tokens": 77,
                                        "extra_body": {"temperature": 0.6}},
                             {"input": 1.0, "cached_input": 0.5, "output": 2.0})
    levels = {e["level"]: e for e in result["levels"]}
    assert set(levels) == {1, 2, 8}
    assert levels[1]["ok"] == 12 and levels[1]["rate_limited"] == 0 and levels[1]["statuses"] == {"200": 12}
    assert levels[8]["rate_limited"] > 0 and levels[8]["statuses"]["429"] == levels[8]["rate_limited"]
    assert levels[8]["rate_limit_headers"].get("retry-after") == "2"
    assert levels[1]["rate_limit_headers"] == {"x-ratelimit-limit-requests": "60"}
    assert levels[1]["completion_tokens_per_call"]["mean"] == 40
    assert levels[1]["reasoning_tokens_per_call"]["mean"] == 10
    assert levels[1]["cost_usd_per_call_mean"] == pytest.approx((80 * 1.0 + 20 * 0.5 + 40 * 2.0) / 1e6)
    assert result["highest_level_without_refusals"] == 2 and result["first_rate_limited_level"] == 8
    assert result["completion_tokens_per_call_mean"] == 40
    assert Chat.peak >= 2
    sent = Chat.calls[0]
    assert sent["request"]["model"] == "stub-model" and sent["request"]["max_tokens"] == 77
    assert sent["request"]["temperature"] == 0.6 and "stream" not in sent["request"]
    assert sent["headers"]["Authorization"] == "Bearer sekret"
    assert "STUB-ANSWER-TEXT" not in json.dumps(result)  # no response text is kept


def test_chat_ramp_stops_when_most_calls_are_refused():
    class Refuse(Chat):
        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            type(self).calls.append(1)
            self._send(429, {"error": {"code": "rate_limited"}})

    with serve(Refuse) as port:
        result = md.run_chat({"base_url": f"http://127.0.0.1:{port}/v1", "model": "m"},
                             {"levels": [1, 4, 16], "calls_per_level": 4}, None)
    assert [e["level"] for e in result["levels"]] == [1]
    assert result["levels"][0]["errors"] == ["rate_limited"]
    assert result["levels"][0]["cost_usd_per_call_mean"] is None


def test_chat_async_teacher_flow():
    with serve(Chat) as port:
        endpoint = {"base_url": f"http://127.0.0.1:{port}/teacher/stub/v1", "model": "stub-model", "async": True}
        old = md.POLL_WAIT
        md.POLL_WAIT = 1
        try:
            result = md.run_chat(endpoint, {"levels": [2], "calls_per_level": 4}, None)
        finally:
            md.POLL_WAIT = old
    level = result["levels"][0]
    assert level["ok"] == 4 and level["statuses"] == {"200": 4}
    assert all(c["headers"].get("Prefer") == "respond-async" for c in Chat.calls)


def test_poll_url_keeps_the_gateway_path_prefix():
    assert md.poll_url("https://gw.example/pfx/teacher/kimi-k3/v1", "/teacher/kimi-k3/calls/abc") == \
        "https://gw.example/pfx/teacher/kimi-k3/calls/abc"
    assert md.poll_url("https://gw.example/teacher/kimi-k3/v1/", "/teacher/kimi-k3/calls/abc") == \
        "https://gw.example/teacher/kimi-k3/calls/abc"
    assert md.poll_url("http://127.0.0.1:8101/v1", "/calls/x") == "http://127.0.0.1:8101/calls/x"
    assert md.poll_url("http://127.0.0.1:8101/v1", "https://gw.example/calls/x") == "https://gw.example/calls/x"


def test_chat_async_through_a_gateway_path_prefix():
    """A gateway behind a path prefix answers poll locations from its own
    root; the poll goes to the prefixed URL, as egress.py sends it."""

    class PrefixChat(Chat):
        def do_GET(self):
            if not self.path.startswith("/gw/"):
                return self._send(404, {"error": {"code": "no_prefix"}})
            self.path = self.path[len("/gw"):]
            return super().do_GET()

    with serve(PrefixChat) as port:
        endpoint = {"base_url": f"http://127.0.0.1:{port}/gw/teacher/stub/v1", "model": "stub-model", "async": True}
        old = md.POLL_WAIT
        md.POLL_WAIT = 1
        try:
            result = md.run_chat(endpoint, {"levels": [1], "calls_per_level": 2}, None)
        finally:
            md.POLL_WAIT = old
    assert result["levels"][0]["statuses"] == {"200": 2}
    assert result["levels"][0]["completion_tokens_per_call"]["mean"] == 40


def test_teacher_measurement_reads_the_gateway_budget(tmp_path):
    with serve(Chat) as port:
        m = {"name": "stub-api", "kind": "teacher-api",
             "endpoint": {"base_url": f"http://127.0.0.1:{port}/teacher/stub/v1", "model": "stub-model", "async": True},
             "price_usd_per_mtok": {"input": 1.0, "output": 4.0},
             "workloads": [{"type": "chat", "levels": [1, 2], "calls_per_level": 3}]}
        old = md.POLL_WAIT
        md.POLL_WAIT = 1
        try:
            out = md.run_measurement(m, {"gpu_query": [str(tmp_path / "no-smi")]}, tmp_path, 8100)
        finally:
            md.POLL_WAIT = old
    assert out.get("error") is None and "models_listed_error" in out
    assert out["budget_before"]["spent_tokens"] == 0 and out["budget_after"]["spent_tokens"] == 6 * 140
    assert out["gateway_charged_tokens"] == 6 * 140
    assert [e["ok"] for e in out["workloads"][0]["levels"]] == [3, 3]
    assert "gpu" not in out["workloads"][0]
    assert md.teacher_budget_url("https://gw.example/teacher/kimi-k3/v1/") == "https://gw.example/teacher/kimi-k3/budget"
    assert md.teacher_budget_url("http://127.0.0.1:8101/v1") is None


def test_chat_transport_error_is_measured():
    result = md.run_chat({"base_url": "http://127.0.0.1:9/v1", "model": "m"},
                         {"levels": [1], "calls_per_level": 2, "call_timeout_sec": 3}, None)
    level = result["levels"][0]
    assert result["error"] == "no call succeeded"
    assert level["ok"] == 0 and level["statuses"] == {"transport_error": 2}
    assert level["errors"] and level["errors"][0].startswith(("URLError", "ConnectionRefusedError"))


def test_requests_file(tmp_path):
    path = tmp_path / "req.jsonl"
    path.write_text(json.dumps({"messages": [{"role": "user", "content": "hi"}], "tools": []}) + "\n")
    assert md.load_requests(str(path))[0]["tools"] == []
    path.write_text(json.dumps({"prompt": "x"}) + "\n")
    with pytest.raises(md.PlanError, match="messages"):
        md.load_requests(str(path))
    assert md.load_requests(None) == md.DEFAULT_REQUESTS


# Servers, rollouts, GPUs.

STUB_SERVER = textwrap.dedent("""
    import json, os, sys, time
    from http.server import BaseHTTPRequestHandler, HTTPServer
    port, out = int(sys.argv[1]), sys.argv[2]
    open(out, "w").write(json.dumps({"cuda": os.environ.get("CUDA_VISIBLE_DEVICES"), "flag": os.environ.get("STUB_FLAG")}))
    time.sleep(float(sys.argv[3]) if len(sys.argv) > 3 else 0)
    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            data = json.dumps({"data": [{"id": "base"}]}).encode()
            self.send_response(200); self.send_header("Content-Length", str(len(data))); self.end_headers()
            self.wfile.write(data)
        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0); self.rfile.read(n)
            data = json.dumps({"choices": [{"finish_reason": "stop", "message": {"content": "x"}}],
                               "usage": {"prompt_tokens": 10, "completion_tokens": 5}}).encode()
            self.send_response(200); self.send_header("Content-Length", str(len(data))); self.end_headers()
            self.wfile.write(data)
        def log_message(self, *a): pass
    HTTPServer(("127.0.0.1", port), H).serve_forever()
""")

FAKE_DEV = textwrap.dedent("""
    import argparse, json, os, sys, time
    from pathlib import Path
    p = argparse.ArgumentParser()
    p.add_argument("--rollout", action="store_true"); p.add_argument("--model-url"); p.add_argument("--model-name")
    p.add_argument("--repeats", type=int); p.add_argument("--concurrency", type=int); p.add_argument("--out")
    p.add_argument("--instance", action="append"); p.add_argument("--api-key-env")
    a = p.parse_args()
    out = Path(a.out); nel = out / "nel" / "swebench-verified-mini_1.0"; nel.mkdir(parents=True)
    (out / "args.json").write_text(json.dumps(vars(a)))
    time.sleep(float(os.environ.get("FAKE_DEV_SLEEP", "0.5")))
    rows, traffic = [], []
    for i, inst in enumerate(a.instance * a.repeats):
        sid = "s%d" % i
        rows.append({"problem_idx": i, "repeat": 0, "reward": 1.0 if i % 2 == 0 else 0.0, "metadata": {"task_id": inst},
                     "scoring_details": {"d153": {"session": sid}, "error_category": None if i < 3 else "agent_timeout"}})
        for k in range(i + 1):
            traffic.append({"session_id": sid, "status_code": 200 if k < 3 else 429, "latency_ms": 1000.0 * (k + 1),
                            "usage": {"prompt_tokens": 1000, "completion_tokens": 100}})
    traffic.append({"session_id": "retry-x", "status_code": 500, "latency_ms": 50.0, "usage": {}})
    (nel / "results.jsonl").write_text("".join(json.dumps(r) + "\\n" for r in rows))
    (nel / "model_traffic.jsonl").write_text("".join(json.dumps(r) + "\\n" for r in traffic))
    (out / "summary.json").write_text(json.dumps({"graded": len(rows), "resolved": (len(rows) + 1) // 2}))
    print(json.dumps({"ok": True}))
""")

FAKE_SMI = textwrap.dedent("""\
    #!/bin/sh
    echo "0, H200 GPU, 143771, 1000, 50"
    echo "1, H200 GPU, 143771, 2000, 70"
    echo "2, H200 GPU, 143771, 10, 0"
""")


@pytest.fixture
def tools(tmp_path):
    (tmp_path / "stub_server.py").write_text(STUB_SERVER)
    (tmp_path / "fake_dev.py").write_text(FAKE_DEV)
    smi = tmp_path / "fake-smi"
    smi.write_text(FAKE_SMI)
    smi.chmod(0o755)
    return tmp_path


def free_port():
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def plan_for(tools, port, **extra):
    return {
        "format": 1, "dev_py": str(tools / "fake_dev.py"), "work_dir": str(tools / "work"),
        "gpu_query": [str(tools / "fake-smi")], "gpu_sample_sec": 0.2, "trajectory_profile_from": "self-2gpu",
        "measurements": [
            {"name": "self-2gpu", "kind": "self", "gpus": "0,1",
             "server": {"argv": [sys.executable, str(tools / "stub_server.py"), "{port}", str(tools / "env.json"), "0.5"],
                        "env": {"STUB_FLAG": "on"}, "port": port, "ready_timeout_sec": 60, "poll_sec": 0.2},
             "endpoint": {"base_url": "http://127.0.0.1:{port}/v1", "model": "base"},
             "price_usd_per_mtok": {"input": 1.0, "output": 10.0},
             "workloads": [{"type": "rollout", "instances": ["django__django-12050", "sphinx-doc__sphinx-8035"],
                            "repeats": 2, "concurrency": 4, "max_wall_sec": 120},
                           {"type": "chat", "levels": [1, 2], "calls_per_level": 4}]},
            {"name": "teacher-api", "kind": "teacher-api",
             "endpoint": {"base_url": "http://127.0.0.1:9/v1", "model": "t"},
             "price_usd_per_mtok": {"input": 2.0, "output": 8.0},
             "workloads": [{"type": "chat", "levels": [1], "calls_per_level": 1, "call_timeout_sec": 3}]},
        ], **extra}


def test_full_run_with_stub_server_fake_dev_and_fake_gpu_query(tools):
    port = free_port()
    plan_path = tools / "plan.json"
    plan_path.write_text(json.dumps(plan_for(tools, port)))
    out = tools / "report.json"
    markdown = tools / "table.md"
    result = subprocess.run([sys.executable, "-B", str(SCRIPT), "--plan", str(plan_path), "--out", str(out),
                             "--markdown", str(markdown)], capture_output=True, text=True, env=ENV, timeout=300)
    assert result.returncode == 1, result.stderr  # the teacher endpoint is down: recorded, not fatal
    assert json.loads(result.stdout.strip().splitlines()[-1])["failed"] == ["teacher-api"]
    report = json.loads(out.read_text())
    assert report["format"] == 1 and report["finished"]
    assert report["gpu_inventory"][0] == {"index": "0", "name": "H200 GPU", "memory_total_mib": 143771.0}
    self_m = report["measurements"]["self-2gpu"]
    assert self_m.get("error") is None
    assert json.loads((tools / "env.json").read_text()) == {"cuda": "0,1", "flag": "on"}
    assert self_m["server"]["ready_s"] is not None and self_m["server"]["exit_code"] is not None
    assert self_m["models_listed"] == ["base"]
    rollout, chat = self_m["workloads"]
    args = json.loads(next((tools / "work").glob("self-2gpu-rollout-*/args.json")).read_text())
    assert args["model_url"] == f"http://127.0.0.1:{port}/v1" and args["model_name"] == "base"
    assert args["repeats"] == 2 and args["concurrency"] == 4
    assert args["instance"] == ["django__django-12050", "sphinx-doc__sphinx-8035"]
    assert rollout["trajectories"] == 4 and rollout["dev_exit"] == 0 and not rollout["timed_out"]
    assert rollout["error_categories"] == {"none": 3, "agent_timeout": 1}
    assert rollout["per_trajectory"]["calls"]["mean"] == 2.5
    assert rollout["per_trajectory"]["completion_tokens"]["mean"] == 250
    assert rollout["per_trajectory"]["prompt_tokens"]["mean"] == 2500
    assert rollout["per_trajectory"]["cost_usd_mean"] == pytest.approx((2500 * 1.0 + 250 * 10.0) / 1e6)
    assert rollout["calls"]["count"] == 11 and rollout["calls"]["rate_limited"] == 1
    assert rollout["calls"]["statuses"] == {"200": 9, "429": 1, "500": 1}
    assert rollout["completion_tokens_total"] == 1000
    assert rollout["trajectories_per_hour"] > 0
    assert rollout["completion_tokens_per_s_per_gpu"] == pytest.approx(rollout["completion_tokens_per_s"] / 2, rel=0.02)
    assert rollout["outcome"] == {"graded": 4, "resolved": 2}
    assert rollout["gpu"]["samples"] > 0 and set(rollout["gpu"]["gpus"]) == {"0", "1"}
    assert rollout["gpu"]["gpus"]["1"] == {"utilization_pct_mean": 70.0, "memory_used_mib_max": 2000.0}
    assert chat["levels"][0]["ok"] == 4 and chat["completion_tokens_per_call_mean"] == 5
    teacher = report["measurements"]["teacher-api"]  # the endpoint is down: recorded, the run went on
    assert teacher["models_listed_error"] and teacher["workloads"][0]["error"] == "no call succeeded"
    est = report["estimates"]
    assert est["basis"]["calls_per_trajectory"] == 2.5 and est["basis"]["prompt_tokens_per_trajectory"] == 2500
    assert est["cost_usd_per_trajectory"]["self-2gpu"] == pytest.approx((2500 * 1.0 + 2.5 * 5 * 10.0) / 1e6, abs=1e-4)
    assert est["cost_usd_per_trajectory"].get("teacher-api") is None
    table = markdown.read_text()
    assert "| self-2gpu (rollout) | 2 |" in table and "| self-2gpu (chat, concurrency" in table
    # The server process group is gone.
    with pytest.raises(OSError):
        import urllib.request

        urllib.request.urlopen(f"http://127.0.0.1:{port}/v1/models", timeout=2)


def test_only_and_rollout_timeout(tools):
    port = free_port()
    plan = plan_for(tools, port)
    plan["measurements"][0]["workloads"] = [{"type": "rollout", "instances": ["django__django-12050"],
                                             "repeats": 1, "max_wall_sec": 1}]
    plan_path = tools / "plan.json"
    plan_path.write_text(json.dumps(plan))
    out = tools / "report.json"
    result = subprocess.run([sys.executable, "-B", str(SCRIPT), "--plan", str(plan_path), "--out", str(out),
                             "--only", "self-2gpu"], capture_output=True, text=True,
                            env={**ENV, "FAKE_DEV_SLEEP": "30"}, timeout=300)
    report = json.loads(out.read_text())
    assert list(report["measurements"]) == ["self-2gpu"]
    rollout = report["measurements"]["self-2gpu"]["workloads"][0]
    assert rollout["timed_out"] is True and rollout["trajectories"] == 0
    assert result.returncode == 0, result.stderr
    bad = subprocess.run([sys.executable, "-B", str(SCRIPT), "--plan", str(plan_path), "--out", str(out),
                          "--only", "nope"], capture_output=True, text=True, env=ENV)
    assert bad.returncode == 2 and "unknown measurements" in bad.stderr


def test_server_that_dies_is_recorded(tools):
    plan = plan_for(tools, free_port())
    plan["measurements"] = plan["measurements"][:1]
    plan["measurements"][0]["server"]["argv"] = [sys.executable, "-c", "import sys; sys.exit(3)"]
    plan_path = tools / "plan.json"
    plan_path.write_text(json.dumps(plan))
    out = tools / "report.json"
    result = subprocess.run([sys.executable, "-B", str(SCRIPT), "--plan", str(plan_path), "--out", str(out)],
                            capture_output=True, text=True, env=ENV, timeout=120)
    assert result.returncode == 1
    m = json.loads(out.read_text())["measurements"]["self-2gpu"]
    assert "exited with 3 before it was ready" in m["error"] and m["server"]["exit_code"] == 3


def test_gpu_sampler_without_the_command(tmp_path):
    sampler = md.GpuSampler([str(tmp_path / "no-such-smi")], 0.1, ["0"])
    with sampler:
        time.sleep(0.2)
    assert sampler.summary() == {"samples": 0, "error": f"{tmp_path / 'no-such-smi'} not found"}
    assert "unavailable" in sampler.inventory()


def test_standard_library_only():
    tree = ast.parse(SCRIPT.read_text())
    modules = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            modules.add(node.module.split(".")[0])
    stdlib = set(sys.stdlib_module_names)
    assert modules <= stdlib | {"__future__"}, modules - stdlib
