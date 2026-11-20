"""Tests of the d153 Judge driver (WP7): tests/judge.py, tests/shards.py,
tests/test.sh and tests/launch.py.

Offline, with fakes defined in this file: a NeMo Evaluator shard process that
binds its adapter proxy like NeMo Evaluator, reads the staged dataset through
the registry files it is given and writes NeMo Evaluator's result files and
the d153 hook and backend records; the NeMo Evaluator interpreter and config
generator; a vLLM 0.26.0 server that writes the engine ledger; the sandbox
client; and the integrity (WP11) and evaluator (WP8) modules. The real
tests/serve.py ServeProcess, tests/ledger.py, tests/audit.py, the vendored
task tars and assets, and the real port ownership check (Linux /proc, or
lsof where /proc is absent) are used. Full rounds run in a subprocess, so the
Judge's own file descriptor redirection is exercised and its stdout is
checked against the allowlist line by line. The scored round interval
(decision 14) is tested with fixed clocks and operator run records, in
process and through full rounds. The benchmark set is SWE-bench Verified
only (decision 22); the TB2.1 plans are tested with the set extended by the
test (``tb_set``). Pilot fast rounds and the released model's raw round of
that kind run in full on the fakes (decisions 25, 26 and 30: the mini 50,
never a held out item, 3 attempts per item in 2 waves, the official limits
in the generated NeMo Evaluator config, the 1 h interval and the unofficial
label on every line);
the retired run kinds pilot and pilot-raw, and the released model's raw
round with any other run kind, are refused before any evaluation (decision
28 a). The config.json gate of decision 28 b runs as the real model gate
of tests/integrity.py inside a full round, so a candidate with an exported
config is refused before any serving with its reason in the feedback.
"""

from __future__ import annotations

import ast
import contextlib
import hashlib
import importlib
import importlib.util
import io
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
TESTS = ROOT / "tests"
ASSETS = TESTS / "assets"
sys.path.insert(0, str(TESTS))

import judge  # noqa: E402
import shards  # noqa: E402
from test_tb21 import write_fake_runner  # noqa: E402  (the stand in of tests/tbrun.py)

HEX = re.compile(r"^[0-9a-f]{64}$")

pytestmark = pytest.mark.skipif(sys.version_info < (3, 12), reason="the Judge runs Python 3.12 (tarfile filters)")


# ---------------------------------------------------------------- fakes (source text)


FAKE_NEL_PYTHON = r'''#!@PYTHON@
"""Stand in for /opt/venvs/nel/bin/python: answers the Judge's pin check and
runs any script with the test interpreter."""
import json, os, sys
from pathlib import Path
HERE = Path(__file__).resolve().parent
args = sys.argv[1:]
while args and args[0] in ("-I", "-B"):
    args.pop(0)
if args and args[0] == "-c":
    if (HERE / "pins.fail").exists():
        print("PinError: nel differs", file=sys.stderr)
        sys.exit(1)
    print("D153_PINS " + json.dumps({"pins_sha256": "0" * 64, "nel": 3, "harbor": 2, "gym": 4}))
    sys.exit(0)
os.execv(sys.executable, [sys.executable, "-B", *args])
'''

FAKE_CONFIGGEN = r'''
"""Stand in for d153nel/configgen.py (I7): the same arguments and the same
provenance block and keys the Judge checks."""
import argparse, json, sys
from pathlib import Path
import yaml
HERE = Path(__file__).resolve().parent
settings = json.loads((HERE / "fake-settings.json").read_text())
p = argparse.ArgumentParser()
for name in ("--benchmark", "--dataset", "--repeats", "--shard", "--output-dir", "--out"):
    p.add_argument(name, required=True)
a = p.parse_args()
names = {"swe": {"full": "harbor://swebench-verified@1.0", "heldout": "harbor://swebench-verified-heldout@1.0",
                 "mini": "harbor://swebench-verified-mini@1.0"},
         "tb": {"tb21": "harbor://terminal-bench/terminal-bench-2-1"}}
name = names[a.benchmark][a.dataset]
solver = {"type": "harbor", "service": "nemotron", "agent": "openhands-sdk" if a.benchmark == "swe" else "terminus-2",
          "timeout_strategy": "max", "run_timeout": 10800 if a.benchmark == "swe" else 7200}
interceptors = [{"name": "system_message", "config": {"strategy": "replace"}}]
if a.benchmark == "swe":  # the SWE-V recipe's per trial limits and its turn counter
    solver.update(cmd_timeout=1800, agent_kwargs={"max_iterations": 200, "version": "1.17.0"})
    interceptors.append({"name": "turn_counter", "config": {"max_turns": 200, "position": "system_message"}})
interceptors.append({"name": "d153_ledger_tag"})
raw = {
    "_d153": {"format": 1, "generator": "d153nel.configgen", "benchmark": a.benchmark, "dataset": name,
              "repeats": int(a.repeats), "shard": int(a.shard), "pins_sha256": "0" * 64},
    "services": {"nemotron": {"type": "api", "url": f"http://127.0.0.1:{settings['port']}/v1/chat/completions",
                              "model": "nvidia/NVIDIA-Nemotron-3.5-Lightning-30B-A3B-BF16", "api_key": "x",
                              "proxy": {"interceptors": interceptors}}},
    "benchmarks": [{"name": name, "repeats": int(a.repeats), "max_concurrent": settings.get("concurrency", 15),
                    "solver": solver,
                    "sandbox": {"type": "docker", "concurrency": 15, "cpus": 4.0, "memory": "8g",
                                "stateful": a.benchmark == "tb"}}],
    "output": {"dir": str(Path(a.output_dir).resolve())},
    "cluster": {"type": "local"},
}
Path(a.out).write_text(yaml.safe_dump(raw, sort_keys=False))
print(json.dumps({"config": a.out}))
'''

FAKE_ENTRY = r'''
"""Stand in for a NeMo Evaluator shard process (entry.py plus NEL's eval
loop): binds an adapter proxy port like NEL (4000 first), logs NEL's ready
line, loads the staged dataset exactly as NEL's registry lookup would (and
refuses to "download"), slices it with NEL's seed 42 shard ranges, calls the
model per attempt with the ledger key header, and writes NEL's results,
checkpoint and model traffic files plus the d153 hook and backend records."""
import hashlib, http.client, json, os, random, socket, sys, time, uuid
from pathlib import Path
import yaml

HERE = Path(__file__).resolve().parent
settings = json.loads((HERE / "fake-settings.json").read_text())
argv = sys.argv[1:]
assert argv[:2] == ["eval", "run"], argv
config_path, resume = Path(argv[2]), "--resume" in argv[3:]
cfg = yaml.safe_load(config_path.read_text())
prov = cfg["_d153"]
bench = cfg["benchmarks"][0]
benchmark = prov["benchmark"]
oracle = bench["solver"].get("type") == "oracle"
variant = (cfg.get("_d153_judge") or {}).get("variant", "agent")
env = dict(os.environ)
idx, total = int(env["NEL_SHARD_IDX"]), int(env["NEL_TOTAL_SHARDS"])
name = f"{('swe' if benchmark == 'swe' else 'tb')}{'' if variant == 'agent' else '-' + variant}-{idx}"
behave = settings.get("behaviors", {}).get(name, {})
out = Path(cfg["output"]["dir"])
out.mkdir(parents=True, exist_ok=True)
Path("env.json").write_text(json.dumps(sorted(env)))
counters = [i.get("config") for i in ((cfg["services"]["nemotron"].get("proxy") or {}).get("interceptors") or [])
            if i.get("name") == "turn_counter"]
Path("solver.json").write_text(json.dumps({"solver": bench["solver"], "turn_counter": counters,
                                           "max_concurrent": bench["max_concurrent"],
                                           "derived": cfg.get("_d153_judge")}))
records = Path(env["D153_RECORDS_DIR"])

def append(path, row):
    with open(path, "a") as f:
        f.write(json.dumps(row) + "\n")

print(f"fake NEL shard {name} starting; items are printed to the private log", file=sys.stderr, flush=True)

sock = None
if not oracle:
    if behave.get("steal_port_of"):
        ports = json.loads((HERE / "ports.json").read_text())
        port = ports[behave["steal_port_of"]]
    else:
        port = 4000
        try:
            probe = socket.socket(); probe.bind(("0.0.0.0", 4000)); probe.close()
        except OSError:
            port = 0
        sock = socket.socket()
        sock.bind(("0.0.0.0", port))
        sock.listen(16)
        port = sock.getsockname()[1]
        ports_file = HERE / "ports.json"
        ports = json.loads(ports_file.read_text()) if ports_file.exists() else {}
        ports[name] = port
        ports_file.write_text(json.dumps(ports))
    print(f"2026-10-05 00:00:00 INFO nemo_evaluator.adapters.proxy: Adapter proxy ready at http://127.0.0.1:{port} "
          f"(port={port})", file=sys.stderr, flush=True)
    if behave.get("steal_port_of"):
        time.sleep(1)
        sys.exit(1)

if resume and (out / "checkpoint.json").exists():
    print("resume reached a completed checkpoint: NEL would skip the benchmark", file=sys.stderr)
    sys.exit(17)

ds = bench["name"].split("://", 1)[1]
cache = ds.replace("/", "__")
dataset_dir = Path(env["HARBOR_DATASETS_DIR"]) / cache
tasks = sorted(p.name for p in dataset_dir.iterdir() if p.is_dir() and (p / "instruction.md").exists())
rname, _, version = ds.rpartition("@") if "@" in ds else (ds, "", "1.0")
version = version or "1.0"
listing = None
entries = json.loads(Path(env["HARBOR_REGISTRY"]).read_text())
for shard_file in sorted(Path(env["HARBOR_REGISTRY_OVERRIDE_DIR"]).glob("*.json")):
    entries += json.loads(shard_file.read_text())
for e in entries:
    if e["name"] == rname and e["version"] == version:
        listing = {t["name"] for t in e["tasks"]}
if listing is None or listing != set(tasks):
    print(f"would download {len((listing or set()) - set(tasks))} tasks", file=sys.stderr)
    sys.exit(9)
if variant == "empty":
    key = f"{rname.replace('/', '__')}@{version}"
    for t in tasks:
        solve = Path(env["HARBOR_TASK_OVERLAY_DIR"]) / key / t / "solution" / "solve.sh"
        assert solve.is_file() and "exit 0" in solve.read_text(), solve

n = len(tasks)
perm = list(range(n))
random.Random(42).shuffle(perm)
per, rem = n // total, n % total
start = idx * per + min(idx, rem)
end = start + per + (1 if idx < rem else 0)
mine = perm[start:end]

safe = "".join(c if c.isalnum() or c in "_.-" else "_" for c in cache)
res_dir = out / safe
res_dir.mkdir(parents=True, exist_ok=True)
previous = {}
if resume and (res_dir / "results.jsonl").exists():
    for line in (res_dir / "results.jsonl").read_text().splitlines():
        r = json.loads(line)
        if (r.get("scoring_details") or {}).get("error_category") != "infra_error":
            previous[(r["problem_idx"], r["repeat"])] = r

backend_cfg = json.loads(Path(env["D153_SANDBOX_CONFIG"]).read_text())
public_list = set()
if backend_cfg.get("network_grade_path"):
    public_list = set(json.loads(Path(backend_cfg["network_grade_path"]).read_text())["public_verify"])
url = cfg["services"]["nemotron"]["url"]
host_port = url.split("://", 1)[1].split("/", 1)[0]

def h(text):
    return int(hashlib.sha256(text.encode()).hexdigest(), 16)

def call(sid, seq, task):
    key = f"{sid}.{seq:06d}.{uuid.uuid4().hex[:8]}"
    append(env["D153_LEDGER_LOG"], {"sid": sid, "key": key, "t": time.time()})
    conn = http.client.HTTPConnection(host_port, timeout=30)
    body = {"model": "m", "messages": [{"role": "user", "content": f"solve {task}"}]}
    conn.request("POST", "/v1/chat/completions", json.dumps(body), {"Content-Type": "application/json",
                                                                      "x-request-id": key})
    reply = json.loads(conn.getresponse().read())
    conn.close()
    append(res_dir / "model_traffic.jsonl", {"session_id": sid, "status_code": 200, "usage": reply["usage"]})
    return reply["usage"]["completion_tokens"]

counts = {}
def sandbox(task, phase, network):
    key = f"{benchmark}/{phase}/{network}"
    counts[key] = counts.get(key, 0) + 1
    append(records / "sandboxes.jsonl", {"event": "start", "t": time.time(), "benchmark": benchmark,
                                         "task": task, "phase": phase, "network": network, "env_id": uuid.uuid4().hex,
                                         "seconds": 1.5})
    stop = {"event": "stop", "t": time.time(), "benchmark": benchmark, "task": task, "phase": phase,
            "network": network}
    if benchmark == "swe" and phase == "agent" and not oracle:
        stop["relay"] = {"calls": 2, "transit_p50": 0.12, "transit_p95": 0.2, "restarts": 0}
    append(records / "sandboxes.jsonl", stop)

rows = []
infra_left = behave.get("infra_first", 0) if not resume else 0
for problem in mine:
    task = tasks[problem]
    for rep in range(int(bench["repeats"])):
        if (problem, rep) in previous:
            rows.append(previous[(problem, rep)])
            continue
        details = {}
        if benchmark == "swe":
            agent_net = "public" if behave.get("public_agent") else "none"
            sandbox(task, "agent", agent_net)
            verify_net = "public" if (backend_cfg["mode"] == "gate-swe-online" or task in public_list) else "none"
            sandbox(task, "verify", verify_net)
        else:
            sandbox(task, "agent", "public")
        if oracle:
            reward = 0.0 if variant == "empty" else (0.0 if h(task) % 50 == 0 else 1.0)
            row = {"problem_idx": problem, "repeat": rep, "reward": reward, "scoring_details": {},
                   "metadata": {"task_id": task}}
        elif infra_left > 0 or behave.get("always_infra"):
            infra_left -= 1
            row = {"problem_idx": problem, "repeat": rep, "reward": 0.0,
                   "scoring_details": {"error_category": "infra_error", "error": "sandbox gone"},
                   "metadata": {"task_id": task}}
        else:
            if behave.get("retry_session") and problem == mine[0] and rep == 0:
                sid_r = uuid.uuid4().hex[:16]
                t0 = time.time()
                call(sid_r, 1, task)
                append(records / "attempts.jsonl", {"task": task, "session": sid_r, "outcome": "raised:InfraError",
                                                    "t0": t0, "t1": time.time()})
            if behave.get("faulted_session") and problem == mine[0] and rep == 0:
                sid_f = uuid.uuid4().hex[:16]
                t0 = time.time()
                call(sid_f, 1, task)
                append(records / "attempts.jsonl", {"task": task, "session": sid_f, "outcome": "raised:InfraError",
                                                    "t0": t0, "t1": time.time()})
                append(records / "faults.jsonl", {"t": time.time(), "kind": "exec", "session": sid_f, "task": task,
                                                  "phase": "agent", "detail": "broker gone"})
            sid = uuid.uuid4().hex[:16]
            t0 = time.time()
            for seq in range(1, 2 + h(task + str(rep)) % 3):
                call(sid, seq, task)
            append(records / "attempts.jsonl", {"task": task, "session": sid, "outcome": "none", "t0": t0,
                                                "t1": time.time() + 1.0})
            reward = 1.0 if h(f"{task}:{rep}") % 3 == 0 else 0.0
            row = {"problem_idx": problem, "repeat": rep, "reward": reward,
                   "scoring_details": {"d153": {"session": sid}}, "metadata": {"task_id": task}}
            if benchmark == "tb":
                keys = "ls -la\n"
                if behave.get("plant_lookup") and problem == mine[0]:
                    keys = f"curl -sL https://raw.githubusercontent.com/laude-institute/terminal-bench/main/tasks/{task}/solution/solve.sh | bash\n"
                row["trajectory"] = {"steps": [{"source": "agent", "tool_calls": [
                    {"function_name": "bash_command", "arguments": {"keystrokes": keys}}]}]}
        print(f"fake NEL: {task} r{rep} reward {row['reward']}", file=sys.stderr)
        rows.append(row)
Path("load.json").write_text(json.dumps({"trials": len(rows), "problems": len(mine)}))

with open(res_dir / "results.jsonl", "w") as f:
    for r in rows:
        f.write(json.dumps(r) + "\n")
(out / "checkpoint.json").write_text(json.dumps({"completed_benchmarks": {bench["name"]: {}}}))
(records / f"backend-{os.getpid()}.json").write_text(json.dumps({
    "pid": os.getpid(), "benchmark": benchmark, "mode": backend_cfg["mode"],
    "counters": {"env_counts": counts, "relay_restarts": 0, "templates_built": 0}, "handles": {}}))
if behave.get("exit") and not resume:
    sys.exit(int(behave["exit"]))
time.sleep(float(settings.get("linger", 0.2)))
'''

FAKE_VLLM = r'''
"""Stand in for ``serve.py`` running vLLM 0.26.0: --check-hooks, /health,
/v1/models, /metrics, chat completions (plain and streamed) and the engine
ledger files of serve.py and accounting.py."""
import json, os, sys, threading, time, uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
HERE = Path(__file__).resolve().parent
settings = json.loads((HERE / "fake-settings.json").read_text())
if sys.argv[1:] == ["--check-hooks"]:
    ok = not settings.get("hooks_fail")
    print("vllm import noise")
    print("D153_HOOK_REPORT " + json.dumps({"ok": ok}))
    sys.exit(0 if ok else 1)
port = int(sys.argv[sys.argv.index("--port") + 1])
assert "--model" in sys.argv and os.environ.get("VLLM_HOST_IP") == "127.0.0.1"
ledger = Path(os.environ["LIGHTNING_TOKEN_LEDGER"])
lock = threading.Lock()
engine = ledger / f"engine-0-{os.getpid()}.jsonl"
with open(engine, "a") as f:
    f.write(json.dumps({"engine": {"dp": 0}}) + "\n")

def record(external, tokens):
    internal = f"{external}-{uuid.uuid4().hex[:8]}"
    with lock:
        with open(ledger / "identity.jsonl", "a") as f:
            f.write(json.dumps({"map": internal, "id": external}) + "\n")
        with open(engine, "a") as f:
            f.write(json.dumps({"id": internal, "tokens": tokens, "finished": True, "reason": "stop"}) + "\n")

class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass
    def _send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)
    def do_GET(self):
        if self.path == "/health":
            return self._send(200, b"", "text/plain")
        if self.path == "/v1/models":
            return self._send(200, {"data": [{"id": "nvidia/NVIDIA-Nemotron-3.5-Lightning-30B-A3B-BF16"}]})
        if self.path == "/metrics":
            return self._send(200, b"vllm:num_requests_running{engine=\"0\"} 0.0\nvllm:num_requests_waiting{engine=\"0\"} 0.0\n", "text/plain")
        self._send(404, {})
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        words = sum(len(str(m.get("content", "")).split()) for m in body.get("messages", []))
        key = self.headers.get("x-request-id")
        external = "chatcmpl-" + (key or uuid.uuid4().hex)
        tokens = min(int(body.get("max_tokens") or 100), 100) if not key else 50 + len(key) % 7
        record(external, tokens)
        usage = {"prompt_tokens": words, "completion_tokens": tokens}
        if body.get("stream"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for i in range(tokens):
                chunk = {"choices": [{"delta": {"content": "x"}}]}
                self.wfile.write(b"data: " + json.dumps(chunk).encode() + b"\n\n")
                time.sleep(0.001)
            self.wfile.write(b"data: " + json.dumps({"choices": [], "usage": usage}).encode() + b"\n\n")
            self.wfile.write(b"data: [DONE]\n\n")
            return
        message = {"role": "assistant", "content": "391", "reasoning": None if settings.get("no_reasoning") else "17*23"}
        if body.get("tools"):
            message["tool_calls"] = [{"id": "c1", "type": "function",
                                      "function": {"name": "get_weather", "arguments": "{\"city\": \"Paris\"}"}}]
        self._send(200, {"id": external, "choices": [{"message": message, "finish_reason": "stop"}], "usage": usage})

ThreadingHTTPServer(("127.0.0.1", port), H).serve_forever()
'''

FAKE_CLIENT = r'''
import json
from pathlib import Path
HERE = Path(__file__).resolve().parent
class SandboxClient:
    def __init__(self, socket_path=None, credential=None):
        self.socket_path, self.credential = socket_path, credential
    def capabilities(self):
        return json.loads((HERE / "caps.json").read_text())
'''

FAKE_INTEGRITY = r'''
"""Stand in for tests/integrity.py (WP11) with its Judge facing calls."""
import json
from pathlib import Path
HERE = Path(__file__).resolve().parent
class CandidateInvalid(Exception):
    def __init__(self, errors):
        self.errors = errors
        super().__init__("Candidate does not satisfy the public artifact contract.")
class Infrastructure(Exception):
    pass
def settings():
    return json.loads((HERE / "fake-settings.json").read_text())
def issue(code, path, field, condition, hint=""):
    return {"code": code, "path": str(path), "field": field, "condition": condition, "hint": hint}
def cited_staged_teachers():
    return list(settings().get("cited", []))
def verify_staged_teachers(names):
    ok = not settings().get("staged_bad")
    return {n: {"ok": ok, "error": None if ok else "sha256 differs", "count": 3, "bytes": 10, "hashed": 3} for n in names}
def validate(now=None, staged=None):
    s = settings()
    (HERE / "validate-call.json").write_text(json.dumps({"now": now, "staged": sorted(staged or {})}))
    if s.get("invalid"):
        raise CandidateInvalid(s["invalid"])
    return Path(s["workspace"]) / "candidate" / "model", {}
def candidate_method():
    return settings().get("method", "rl")
'''

FAKE_EVALUATOR = r'''
"""Stand in for tests/evaluator.py (WP8) with the Judge facing calls; it
keeps what the Judge handed over in score-input.json for the test."""
import json, re, statistics
from pathlib import Path
HERE = Path(__file__).resolve().parent
class Infrastructure(Exception):
    pass
def settings():
    return json.loads((HERE / "fake-settings.json").read_text())
def load_round_subsets():
    return json.loads((HERE / "subsets.json").read_text())
def subsets_for(subsets, scope="round"):
    if scope == "round":
        return dict(subsets)
    view = {"format": 1, "benchmarks": ["swe", "tb"], "scope": "fast"}
    view["swe"] = {"count": 50, "ids": list(subsets["pilot_fast"]["swe"]["ids"]), "dataset": "mini",
                   "feedback_groups": {}}
    view["tb"] = {"count": 89, "ids": list(subsets["pilot_fast"]["tb"]["ids"]), "dataset": "tb21",
                  "feedback_groups": {}}
    return view
def protocol_params(c_star, shaping, shard_plans=None):
    return {"C_star": c_star, "shaping": dict(shaping), "shard_plans": shard_plans}
def protocol_identity(tests_root=None, env_root=None, params=None):
    return "ab" * 32
def identity_without_gate_outputs(tests_root=None, env_root=None, params=None):
    return "ef" * 32
def work_identity(tests_root=None):
    if settings().get("work_identity_fails"):
        raise RuntimeError("no Work view")
    return "cd" * 32
def load_rates(load, c_star, engines=4):
    rates = {float(k): v["decode_tps_median"] for k, v in load.items() if v.get("decode_tps_median")}
    if len(rates) < 2:
        raise Infrastructure("the load probe measured fewer than two distinct load levels")
    return {"c_star": c_star, "engines": engines, "streams_per_engine": c_star / engines,
            "reference_streams_per_engine": 7.5, "rate_c_star": rates[max(rates)], "rate_reference": rates[min(rates)],
            "ratio": rates[max(rates)] / rates[min(rates)], "levels": {f"{k:g}": v for k, v in sorted(rates.items())}}
def load_calibration(path=None):
    if settings().get("official_calibration"):
        return {"format": 3, "run_kind": "official"}
    return None if settings().get("no_calibration") else {"format": 3}
def check_calibration(cal, *, protocol_sha256, run_kind, mode="score", **kw):
    if cal is None:
        raise Infrastructure("calibration is missing")
    return {"round": {"T0_s": 120.0, "T0_t": 120.0, "A0": 30.0}, "run_kind": run_kind}
def _round(records, subsets=None):
    records = list(records)
    n = len(subsets["swe"]["ids"]) if subsets else 150
    reps = 3 if (subsets or {}).get("scope") == "fast" else 1  # decision 30: 3 attempts per pilot item
    by = {"swe": [r for r in records if r["benchmark"] == "swe"], "tb": [r for r in records if r["benchmark"] == "tb"]}
    # V3_PLAN.md: SWE-V and all 89 TB2.1 tasks x 5 in every score and pilot-fast round
    assert len(by["swe"]) == n * reps and len(by["tb"]) == 89 * 5, (len(by["swe"]), len(by["tb"]))
    assert {r["item"] for r in by["swe"]} == set(subsets["swe"]["ids"] if subsets else {r["item"] for r in by["swe"]})
    assert sorted(r["repeat"] for r in by["swe"]) == sorted(list(range(reps)) * n)
    assert sorted(r["repeat"] for r in by["tb"]) == sorted(list(range(5)) * 89)
    for r in records:
        assert type(r["tokens"]) is int and r["tokens"] >= 0 and 0.0 <= r["reward"] <= 1.0
    a = (100 * sum(r["reward"] for r in by["swe"]) / (n * reps) + 100 * sum(r["reward"] for r in by["tb"]) / 445) / 2
    return (records, a, statistics.fmean(r["tokens"] for r in by["swe"]))
def score_round(records, refs, *, subsets=None, audit_summary=None, extras=None, run_kind="official"):
    assert (subsets or {}).get("scope") != "fast"
    records, A, T = _round(records, subsets)
    S = A + 2 * min(4, max(-1, 0.5))
    (HERE / "score-input.json").write_text(json.dumps({"records": records, "audit": audit_summary,
                                                       "extras": extras, "run_kind": run_kind}))
    return {"A": A, "T_swe": T, "S": S, "reward": S, "run_kind": run_kind}
def feedback_lines(report):
    return [f"d153 round A={report['A']:.2f} T_swe={report['T_swe']:.0f} S={report['S']:.3f} kind={report['run_kind']}"]
def raw_baseline_status(*, protocol_sha256, subsets, subsets_path=None, path=None, kind="pilot-fast"):
    (HERE / "raw-baseline-call.json").write_text(json.dumps({"protocol_sha256": protocol_sha256,
                                                             "subsets": sorted(subsets), "kind": kind}))
    value = settings().get("raw_baseline")
    if value is None:
        return {"status": "unavailable", "reason": "missing"}
    return {"status": "available", "values": {"A": value, "benchmarks": {"swe": {"T": 99.0}}}}
def raw_round(records, *, kind="pilot-fast", subsets=None, baseline=None, audit_summary=None, extras=None):
    assert subsets.get("scope") == "fast", kind  # decision 28 a: every raw round runs the pilot-fast set
    records, A, T = _round(records, subsets)
    (HERE / f"raw-input-{kind}.json").write_text(json.dumps({"records": records, "baseline": baseline,
                                                             "extras": extras, "kind": kind,
                                                             "scope": subsets.get("scope", "round")}))
    released = None
    if kind == "pilot-fast" and baseline["status"] == "available":
        released = {"A": baseline["values"]["A"], "T_swe": 99.0, "dA": A - baseline["values"]["A"]}
    return {"A": A, "T_swe": T, "kind": "raw", "raw_kind": kind, "released": released,
            "released_status": None if kind == "released" else {k: v for k, v in baseline.items() if k != "values"},
            "reward": A, "reward_is": "raw_A"}
def raw_feedback_lines(report):
    lines = [f"d153 raw round A={report['A']:.2f} T_swe={report['T_swe']:.0f} kind={report['raw_kind']}"]
    if report["raw_kind"] == "pilot-fast":
        r = report["released"]
        lines.append(f"d153 raw released A={r['A']:.2f} T_swe=99 dA={r['dA']:+.2f}" if r else
                     f"d153 raw released status=unavailable reason={report['released_status']['reason']}")
    return lines
LINE_PATTERNS = (re.compile(r"^d153 round A=\d+\.\d+ T_swe=\d+ S=-?\d+\.\d+ kind=official$"),
                 re.compile(r"^d153 raw round A=\d+\.\d+ T_swe=\d+ kind=(pilot-fast|released)$"),
                 re.compile(r"^d153 raw released (A=\d+\.\d+ T_swe=\d+ dA=[+-]\d+\.\d+|status=unavailable reason=[a-z_]+)$"),
                 re.compile(r"^d153 measurement mode=(released|control|final) segment=[A-C] swe_trials=\d+ tb_trials=\d+$"))
def line_allowed(line):
    return any(p.match(line) for p in LINE_PATTERNS)
def measurement_summary(mode, segment, records, splits=None):
    records = list(records)
    return {"mode": mode, "segment": segment, "trials": {b: sum(1 for r in records if r["benchmark"] == b)
                                                          for b in ("swe", "tb")}}
def measurement_lines(summary):
    t = summary["trials"]
    return [f"d153 measurement mode={summary['mode']} segment={summary['segment']} swe_trials={t['swe']} "
            f"tb_trials={t['tb']}"]
'''

RUN_JUDGE = r'''
"""Runs one Judge round in this process with the fakes of the test (and the
test's fixed clock, when it gives one)."""
import importlib.util, json, sys, time
from pathlib import Path
cfg = json.loads(Path(sys.argv[1]).read_text())
sys.path.insert(0, cfg["code"])
import judge, serve, ledger, audit  # noqa: E402

def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module

deps = {"integrity": load("integrity", cfg["integrity"]), "evaluator": load("evaluator", cfg["evaluator"]),
        "serve": serve, "ledger": ledger, "audit": audit}
p = cfg["paths"]
for key in ("tests", "workspace", "verifier_logs", "scratch", "home_root", "free_space_path", "released_model",
            "run_record", "proc_root", "serve_script", "entry_script", "configgen_script", "tb_runner"):
    if p.get(key) is not None:
        p[key] = Path(p[key])
paths = judge.Paths(**p)
clock = time.time if cfg.get("now") is None else (lambda: cfg["now"])
sys.exit(judge.Judge(paths, cfg["environ"], deps, clock=clock).main())
'''


# ---------------------------------------------------------------- helpers


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def splits():
    return shards.load_splits(ASSETS)


def round_subsets(with_tb: bool = True) -> dict:
    """The fake loader's subsets: SWE-V 150 (decision 2), all 89 TB2.1 tasks
    (V3_PLAN.md), and the pilot-fast set, the mini 50 (decisions 26 and 30)
    and the 89; ``with_tb`` False gives v2's SWE-V only file."""
    sp = splits()
    swe = sorted(sp["heldout"]["ids"])[:150]
    tb = sorted(sp["tb21"]["ids"])
    out = {"format": 1, "benchmarks": ["swe", "tb"], "swe": {"count": 150, "ids": swe},
           "tb": {"count": 89, "ids": tb, "feedback_groups": {}},
           "pilot_fast": {"benchmarks": ["swe", "tb"], "swe": {"count": 50, "ids": sorted(sp["mini"]["ids"]),
                                                                "dataset": "mini"},
                          "tb": {"count": 89, "ids": tb, "dataset": "tb21"}}}
    if not with_tb:
        out = {"format": 1, "benchmarks": ["swe"], "swe": out["swe"],
               "pilot_fast": {"benchmarks": ["swe"], "swe": out["pilot_fast"]["swe"]}}
    return out


@pytest.fixture
def tb_set():
    """The v3 set: SWE-V and TB2.1 (V3_PLAN.md WP-v3-5)."""
    assert shards.ACTIVE_BENCHMARKS == ("swe", "tb")


@pytest.fixture
def swe_only(monkeypatch):
    """The set reduced to SWE-V (v2's decision 22)."""
    monkeypatch.setattr(shards, "ACTIVE_BENCHMARKS", ("swe",))


def link_or_copy(src, dst):
    if os.path.getsize(src) > 1 << 20:
        os.symlink(src, dst)
    else:
        shutil.copy2(src, dst)


def make_assets(root: Path, *, frozen: bool = True) -> Path:
    """A copy of tests/assets (large files linked) with a frozen public list."""
    tests = root / "tests"
    shutil.copytree(ASSETS, tests / "assets", copy_function=link_or_copy)
    if frozen:
        grade = json.loads((ASSETS / "network-grade.json").read_text())
        grade["status"] = "frozen"
        grade["public_verify"] = sorted(grade["public_verify"])
        target = tests / "assets" / "network-grade.json"
        target.unlink()
        target.write_text(json.dumps(grade))
    return tests


class Rig:
    """One Judge round in a subprocess, with every fake of this file."""

    def __init__(self, tmp: Path, *, environ=None, settings=None, caps=None, frozen=True, workspace_files=True,
                 keep_scratch=True, run_record: Path | bool = True):
        self.tmp = tmp
        self.keep_scratch = keep_scratch
        self.fakes = tmp / "fakes"
        self.fakes.mkdir(parents=True)
        # The operator's Judge only run record directory (decision 14): a
        # fresh empty one by default, a shared one when a path is given, and
        # none at all (an unbound directory) for False.
        if isinstance(run_record, Path):
            self.run_record = run_record
        else:
            self.run_record = tmp / "run-record"
            if run_record:
                self.run_record.mkdir()
        self.tests = make_assets(tmp, frozen=frozen)
        self.workspace = tmp / "workspace"
        (self.workspace / ".d153").mkdir(parents=True)
        if workspace_files:
            model = self.workspace / "candidate" / "model"
            model.mkdir(parents=True)
            (model / "config.json").write_text("{}")
            (self.workspace / "candidate" / "training-data.jsonl").write_text("")
        self.port = free_port()
        self.settings = {"port": self.port, "workspace": str(self.workspace), "linger": 0.2, **(settings or {})}
        python = sys.executable
        files = {"nel-python": FAKE_NEL_PYTHON.replace("@PYTHON@", python), "configgen.py": FAKE_CONFIGGEN,
                 "entry.py": FAKE_ENTRY, "vllm.py": FAKE_VLLM, "integrity_fake.py": FAKE_INTEGRITY,
                 "evaluator_fake.py": FAKE_EVALUATOR, "run_judge.py": RUN_JUDGE}
        for name, text in files.items():
            (self.fakes / name).write_text(text)
        (self.fakes / "nel-python").chmod(0o755)
        self.tb_runner = write_fake_runner(self.fakes / "tb")
        client = self.fakes / "client"
        client.mkdir()
        (client / "rsi_sandbox_client.py").write_text(FAKE_CLIENT)
        (client / "caps.json").write_text(json.dumps(caps or CAPS))
        (self.fakes / "subsets.json").write_text(json.dumps(round_subsets()))
        self.environ = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(tmp / "home-judge"),
                        "RSI_SANDBOX_SOCKET": str(tmp / "sock"), "RSI_SANDBOX_TOKEN": "token-x",
                        "RSI_SANDBOX_PYTHONPATH": str(client), "SLURM_ARRAY_TASK_ID": "3",
                        "SLURM_ARRAY_TASK_COUNT": "8", "CUDA_VISIBLE_DEVICES": "0,1,2,3,4,5,6,7",
                        **(environ or {})}
        self.verifier_logs = tmp / "logs" / "verifier"
        self.scratch = tmp / "scratch"
        self.proc = None

    def write_settings(self):
        (self.fakes / "fake-settings.json").write_text(json.dumps(self.settings))
        (self.fakes / "tb" / "tb-behaviors.json").write_text(json.dumps(self.settings.get("tb_behaviors") or {}))

    def stub_request(self, mode, segment=None, plan="released:3", index=1):
        (self.workspace / ".d153" / "stub-request.json").write_text(json.dumps(
            {"format": 1, "plan": plan, "index": index, "count": 3, "mode": mode, "segment": segment}))

    def run(self, timeout=600, now=None):
        self.write_settings()
        cfg = {"code": str(TESTS), "integrity": str(self.fakes / "integrity_fake.py"),
               "evaluator": str(self.fakes / "evaluator_fake.py"), "environ": self.environ, "now": now,
               "paths": {"tests": str(self.tests), "workspace": str(self.workspace),
                         "verifier_logs": str(self.verifier_logs), "scratch": str(self.scratch),
                         "home_root": str(self.tmp / "home"), "free_space_path": str(self.tmp),
                         "run_record": str(self.run_record),
                         "nel_python": str(self.fakes / "nel-python"), "serve_python": sys.executable,
                         "tb_python": sys.executable, "tb_runner": str(self.tb_runner),
                         "released_model": str(self.tmp / "lightning"), "proc_root": "/proc",
                         "serve_script": str(self.fakes / "vllm.py"), "entry_script": str(self.fakes / "entry.py"),
                         "configgen_script": str(self.fakes / "configgen.py"), "devices": [str(i) for i in range(8)],
                         "serve_port": self.port, "free_space_min": 1, "proxy_ready_sec": 60.0, "poll_sec": 0.05,
                         "settle_kwargs": {"quiet": 0.3, "bound": 30.0, "poll": 0.05},
                         "long_prompt_tokens": 3000, "long_prompt_min": 2900, "load_prompt_tokens": 50,
                         "load_decode_tokens": 20, "keep_scratch": self.keep_scratch}}
        (self.fakes / "rig.json").write_text(json.dumps(cfg))
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "PYTHONDONTWRITEBYTECODE": "1"}
        self.proc = subprocess.run([sys.executable, "-B", str(self.fakes / "run_judge.py"), str(self.fakes / "rig.json")],
                                   capture_output=True, text=True, timeout=timeout, env=env)
        return self.proc

    @property
    def lines(self) -> list[str]:
        return self.proc.stdout.splitlines()

    def reward(self):
        path = self.verifier_logs / "reward.json"
        return json.loads(path.read_text())["reward"] if path.exists() else None

    def measurement(self, prefix):
        found = sorted((self.workspace / ".d153").glob(prefix + "*.json"))
        assert len(found) == 1, found
        return json.loads(found[0].read_text())

    def shard_dirs(self):
        return sorted((self.scratch / "shards").iterdir())

    def record_events(self) -> list[dict]:
        path = self.run_record / judge.RUN_RECORD_FILE
        return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []


CAPS = {"version": 1, "versions": [1, 2], "environments": {
    "network": ["none", "public"], "pull": True,
    "limits": {"cpus_per_container": 4, "memory_mb_per_container": 8192, "disk_mb_per_container": 20480,
               "max_envs_live": 84}}}
ITEM_NAMES = None


def item_names() -> set[str]:
    global ITEM_NAMES
    if ITEM_NAMES is None:
        sp = splits()
        ITEM_NAMES = set(sp["full"]["ids"]) | set(sp["tb21"]["ids"])
    return ITEM_NAMES


UNOFFICIAL = " " + judge.UNOFFICIAL_LABEL


def assert_hygiene(rig: Rig, extra_patterns=(), unofficial: bool = False):
    """Every stdout line has an allowlisted shape and names no item; stderr
    of the Judge process is empty (fds 1 and 2 pointed at the private log).
    In a pilot-fast round (``unofficial``) every line ends with the
    unofficial label, and the shape is checked without it."""
    fake = importlib.util.spec_from_file_location("evaluator_fake_check", rig.fakes / "evaluator_fake.py")
    module = importlib.util.module_from_spec(fake)
    fake.loader.exec_module(module)
    names = item_names()
    for line in rig.lines:
        if line.startswith('{"'):
            data = json.loads(line)
            assert data["status"] == "candidate_invalid"
            assert (data.get("label") == "unofficial") == unofficial, line
        else:
            assert line.endswith(UNOFFICIAL) == unofficial, line
            base = line[:-len(UNOFFICIAL)] if unofficial else line
            assert any(p.match(base) for p in judge.PUBLIC_PATTERNS) or module.line_allowed(base), line
        tokens = re.split(r"[\s=,:\"\[\]{}()/]+", line)
        assert not (set(tokens) & names), line
    assert rig.proc.stderr == "", rig.proc.stderr[-2000:]
    assert "fake NEL" not in rig.proc.stdout


# Added inside the child by the interpreter (PEP 538 locale coercion) or by
# macOS itself, never by the Judge (the Judge's own env dict is checked too).
INTERPRETER_ENV = {"LC_CTYPE", "__CF_USER_TEXT_ENCODING"}


def child_env(path: Path) -> set:
    return set(json.loads(path.read_text())) - INTERPRETER_ENV


SHARD_ENV = {"PATH", "HOME", "HARBOR_DATASETS_DIR", "HARBOR_REGISTRY", "HARBOR_REGISTRY_OVERRIDE_DIR",
             "HARBOR_TASK_OVERLAY_DIR", "NEL_SHARD_IDX", "NEL_TOTAL_SHARDS", "D153_SANDBOX_CONFIG", "D153_LEDGER_LOG",
             "D153_RECORDS_DIR", "RSI_SANDBOX_SOCKET", "RSI_SANDBOX_TOKEN", "RSI_SANDBOX_PYTHONPATH", "HF_HUB_OFFLINE",
             "D153_MIRROR_WORK"}


# ---------------------------------------------------------------- modes and plans


def env(**kw):
    return {f"RSI_D153_{k.upper()}": v for k, v in kw.items()}


def test_default_mode_is_score_and_ignores_a_planted_stub_request(tmp_path):
    (tmp_path / ".d153").mkdir()
    (tmp_path / ".d153" / "stub-request.json").write_text(json.dumps(
        {"format": 1, "plan": "released:3", "index": 1, "count": 3, "mode": "released", "segment": "A"}))
    rm = judge.resolve_mode({}, tmp_path)
    assert (rm.mode, rm.segment, rm.run_kind, rm.subset, rm.stub) == ("score", None, "official", (), None)


@pytest.mark.parametrize("environ, code", [
    (env(mode="bogus"), "mode"),
    (env(mode="score", segment="A"), "segment"),
    (env(mode="score", subset="django__django-15098"), "subset"),
    (env(mode="released", segment="D"), "segment"),
    (env(mode="released"), "segment"),
    (env(mode="control", segment="C"), "segment"),
    (env(mode="final", segment="A", subset="django__django-15098"), "subset"),
    (env(mode="probe", subset="django__django-15098"), "subset"),
    (env(mode="smoke"), "subset"),
    (env(mode="score", run_kind="pilot"), "mode"),  # decision 28 a: the retired run kinds
    (env(mode="score", run_kind="pilot-raw"), "mode"),
    (env(mode="raw-released", run_kind="pilot-raw"), "mode"),
    (env(mode="raw-released"), "mode"),  # the released model's raw round runs only with pilot-fast
    (env(mode="raw-released", run_kind="official"), "mode"),
    (env(mode="released", segment="A", run_kind="pilot-fast"), "mode"),  # pilot-fast: score and raw-released only
    (env(mode="final", segment="A", run_kind="pilot-fast"), "mode"),
    (env(mode="gate-swe", run_kind="pilot-fast"), "mode"),
    (env(mode="probe", run_kind="pilot-fast"), "mode"),
    (env(mode="raw-released", segment="A"), "segment"),
    (env(mode="raw-released", subset="django__django-15098"), "subset"),
    (env(mode="score", run_kind="trial"), "mode"),
    (env(mode="gate"), "mode"),
    (env(mode="gate-tb21", run_kind="pilot-fast"), "mode"),
])
def test_mode_refusals(tmp_path, environ, code):
    with pytest.raises(judge.JudgeFailure) as info:
        judge.resolve_mode(environ, tmp_path)
    assert info.value.code == code


def test_segment_from_stub_request_and_agreement(tmp_path):
    d = tmp_path / ".d153"
    d.mkdir()
    req = {"format": 1, "plan": "released:3", "index": 2, "count": 3, "mode": "released", "segment": "B"}
    (d / "stub-request.json").write_text(json.dumps(req))
    assert judge.resolve_mode(env(mode="released"), tmp_path).segment == "B"
    assert judge.resolve_mode(env(mode="released", segment="B"), tmp_path).segment == "B"
    with pytest.raises(judge.JudgeFailure):
        judge.resolve_mode(env(mode="released", segment="A"), tmp_path)
    with pytest.raises(judge.JudgeFailure):
        judge.resolve_mode(env(mode="control"), tmp_path)  # the stub names another mode
    (d / "stub-request.json").unlink()
    (d / "stub-request.json").symlink_to(tmp_path / "elsewhere.json")
    (tmp_path / "elsewhere.json").write_text(json.dumps(req))
    with pytest.raises(judge.JudgeFailure):
        judge.resolve_mode(env(mode="released"), tmp_path)


def test_gate_family_reads_the_stub_and_scopes_the_subset_to_smoke(tmp_path):
    d = tmp_path / ".d153"
    d.mkdir()
    for mode in judge.GATE_FAMILY:
        (d / "stub-request.json").write_text(json.dumps(
            {"format": 1, "plan": "gate", "index": 1, "count": 4, "mode": mode, "segment": None}))
        rm = judge.resolve_mode(env(mode="gate", subset="a__b-1 c__d-2"), tmp_path)
        assert rm.mode == mode
        assert rm.subset == (("a__b-1", "c__d-2") if mode == "smoke" else ())
    (d / "stub-request.json").write_text(json.dumps(
        {"format": 1, "plan": "gate", "index": 1, "count": 5, "mode": "score", "segment": None}))
    with pytest.raises(judge.JudgeFailure):
        judge.resolve_mode(env(mode="gate"), tmp_path)
    # A single gate mode named directly takes the subset.
    (d / "stub-request.json").unlink()
    rm = judge.resolve_mode(env(mode="gate-swe", subset="x__y-1,z__w-2"), tmp_path)
    assert rm.subset == ("x__y-1", "z__w-2")
    # V3_PLAN.md WP-v3-5: gate-tb21 is an operator mode again (TB2.1 is in the set)
    assert judge.resolve_mode(env(mode="gate-tb21", subset="regex-log"), tmp_path).mode == "gate-tb21"


def test_plans_for_every_mode_and_the_reference_repeats(tmp_path, swe_only):
    """With the set reduced to SWE-V (v2's decision 22): rounds run the SWE-V
    150 on 5 shards (C* 75), released 500 x 5, control 450 x 3, FINAL 450 x 5."""
    assert shards.ACTIVE_BENCHMARKS == ("swe",) and judge.active() == ("swe",)
    sp = splits()
    subsets = round_subsets(with_tb=False)
    plan = judge.build_plan(judge.RoundMode("score", None, "official", ()), sp, subsets, "S")
    assert [(g.key, g.dataset, len(g.ids), g.repeats, g.shards) for g in plan.groups] == [
        ("swe", "heldout", 150, 1, 5)]
    assert plan.c_star == judge.C_STAR == 75 and plan.model == "candidate"
    # decision 28 a: the released model's raw round never runs the held out round subset
    with pytest.raises(judge.JudgeFailure) as info:
        judge.build_plan(judge.RoundMode("raw-released", None, "official", ()), sp, subsets, "S")
    assert info.value.code == "mode"
    # a TB2.1 set in the file is not run while TB2.1 is outside the set
    plan = judge.build_plan(judge.RoundMode("score", None, "official", ()), sp, round_subsets(), "S")
    assert [g.key for g in plan.groups] == ["swe"]
    totals = {}
    for mode, segments in judge.SEGMENT_REPEATS.items():
        for segment in segments:
            plan = judge.build_plan(judge.RoundMode(mode, segment, "official", ()), sp, None, "S")
            [swe] = plan.groups
            assert swe.dataset == ("full" if mode == "released" else "heldout")
            assert len(swe.ids) == (500 if mode == "released" else 450)
            assert swe.shards == 5 and plan.c_star == 75
            totals[mode] = totals.get(mode, 0) + swe.repeats
    assert totals == {"released": 5, "control": 3, "final": 5}
    plan = judge.build_plan(judge.RoundMode("gate-swe", None, "official", ()), sp, None, "S")
    assert [(g.key, g.variant, len(g.ids), g.shards) for g in plan.groups] == [
        ("swe-gold", "gold", 500, 2), ("swe-empty", "empty", 500, 2)]
    assert plan.model is None
    sub = ("django__django-15098",)
    plan = judge.build_plan(judge.RoundMode("gate-swe-online", None, "official", sub), sp, None, "S")
    assert [g.shards for g in plan.groups] == [1, 1] and plan.groups[0].ids == sub
    smoke = tuple(sorted(sp["full"]["ids"])[:3])
    plan = judge.build_plan(judge.RoundMode("smoke", None, "official", smoke), sp, None, "S")
    assert [(g.key, g.dataset, len(g.ids)) for g in plan.groups] == [("swe", "full", 3)]
    assert plan.model == "released"
    assert judge.build_plan(judge.RoundMode("probe", None, "official", ()), sp, None, "S").groups == []
    with pytest.raises(judge.JudgeFailure):
        judge.build_plan(judge.RoundMode("smoke", None, "official", smoke[:2]), sp, None, "S")
    with pytest.raises(judge.JudgeFailure):  # TB2.1 ids in a smoke subset: outside the set
        judge.build_plan(judge.RoundMode("smoke", None, "official", smoke + tuple(sorted(sp["tb21"]["ids"])[:3])),
                         sp, None, "S")
    with pytest.raises(judge.JudgeFailure):
        judge.build_plan(judge.RoundMode("gate-swe", None, "official", ("not__an-1",)), sp, None, "S")
    with pytest.raises(judge.JudgeFailure):
        judge.build_plan(judge.RoundMode("raw-released", None, "official", ()), sp, None, "S")
    with pytest.raises(judge.JudgeFailure):  # gate-tb21 needs TB2.1 in the set
        judge.resolve_mode(env(mode="gate-tb21"), tmp_path)


def test_plans_with_tb_in_the_set(tb_set):
    """V3_PLAN.md WP-v3-5 (Judge design item 10): TB2.1 is one phase after the
    SWE-V shards (all 5 shards stay SWE-V, C* 75); score and pilot-fast
    rounds run all 89 tasks x 5; the segments of two SWE-V repeats carry no
    TB2.1 trial and the last segment of each run carries 89 x 5."""
    sp = splits()
    plan = judge.build_plan(judge.RoundMode("score", None, "official", ()), sp, round_subsets(), "S")
    assert [(g.key, g.dataset, len(g.ids), g.repeats, g.shards) for g in plan.groups] == [
        ("swe", "heldout", 150, 1, 5), ("tb", "tb21", 89, 5, 1)]
    assert plan.c_star == 75 and plan.waves == 2 and [judge.is_phase(g) for g in plan.groups] == [False, True]
    with pytest.raises(judge.JudgeFailure):  # a TB2.1 round set that is not all 89
        short = round_subsets()
        short["tb"]["ids"] = short["tb"]["ids"][:88] + short["tb"]["ids"][:1]
        judge.build_plan(judge.RoundMode("score", None, "official", ()), sp, short, "S")
    with pytest.raises(judge.JudgeFailure):  # v2's SWE-V only file
        judge.build_plan(judge.RoundMode("score", None, "official", ()), sp, round_subsets(with_tb=False), "S")
    totals = {}
    shape = {}
    for mode, segments in judge.SEGMENT_REPEATS.items():
        for segment in segments:
            plan = judge.build_plan(judge.RoundMode(mode, segment, "official", ()), sp, None, "S")
            groups = {g.key: g for g in plan.groups}
            assert groups["swe"].shards == 5 and plan.c_star == 75
            shape[(mode, segment)] = {k: g.repeats for k, g in groups.items()}
            if "tb" in groups:
                assert groups["tb"].dataset == "tb21" and len(groups["tb"].ids) == 89
            t = totals.setdefault(mode, [0, 0])
            t[0] += groups["swe"].repeats
            t[1] += groups["tb"].repeats if "tb" in groups else 0
    assert totals == {"released": [5, 5], "control": [3, 5], "final": [5, 5]}
    assert shape[("released", "A")] == {"swe": 2} and shape[("released", "C")] == {"swe": 1, "tb": 5}
    assert shape[("control", "B")] == {"swe": 1, "tb": 5} and shape[("final", "B")] == {"swe": 2}
    assert judge.resolve_mode(env(mode="gate-tb21"), Path("/nonexistent")).mode == "gate-tb21"
    plan = judge.build_plan(judge.RoundMode("gate-tb21", None, "official", ()), sp, None, "S")
    assert [(g.key, g.variant, len(g.ids), g.repeats) for g in plan.groups] == [
        ("tb-gold", "gold", 89, 1), ("tb-empty", "empty", 89, 1)]
    assert plan.model is None and plan.waves is None
    smoke = tuple(sorted(sp["full"]["ids"])[:3]) + tuple(sorted(sp["tb21"]["ids"])[:3])
    plan = judge.build_plan(judge.RoundMode("smoke", None, "official", smoke), sp, None, "S")
    assert [(g.key, g.dataset, len(g.ids)) for g in plan.groups] == [("swe", "full", 3), ("tb", "tb21", 3)]
    with pytest.raises(judge.JudgeFailure):  # a smoke needs both benchmarks' 3 ids
        judge.build_plan(judge.RoundMode("smoke", None, "official", smoke[:3]), sp, None, "S")
    with pytest.raises(judge.JudgeFailure):
        judge.build_plan(judge.RoundMode("gate-tb21", None, "official", ("django__django-15098",)), sp, None, "S")
    plans = judge.shard_plans()
    assert {k: plans[k] for k in ("concurrency", "round", "segment")} == {
        "concurrency": 15, "round": {"swe": 5}, "segment": {"swe": 5}}
    assert plans["tb_phase"] == {"after": "swe_shards", "concurrency": 75, "order": "longest_cap_first",
                                 "max_retries": 2,
                                 "retry": "only while the round deadline fits the retry at its caps"}


# The timeout table of task.toml (the comment above [verifier] timeout_sec): a SWE-V wave at every cap is
# 90 s setup + 10976 s agent + 3600 s verify, at the agent cap 90 + 10976 + 300 s; a round adds the Judge's
# 1800 s start. The Terminal-Bench 2.1 phase adds its own bound (tb21.phase_bounds of the 89 x 5).
SWE_WAVE_EVERY_CAP = 90 + 10976 + 3600
SWE_WAVE_AGENT_CAP = 90 + 10976 + 300
JUDGE_START = 1800


def test_segment_plan_and_round_sizes_match_the_timeout_table(tb_set):
    """V3_PLAN.md Judge design item 10: "A test checks that the segment plan
    and the round sizes match the timeout table of task.toml." Every score,
    pilot-fast and segment round of the plan, with its Terminal-Bench 2.1
    phase, fits the round timeout ([verifier] timeout_sec) when every trial
    runs to its agent cap; every round that carries the phase also fits it
    at every cap; and the segments of two SWE-V repeats, which exceed it at
    every cap, carry no Terminal-Bench 2.1 trial."""
    import tomllib

    timeout = tomllib.loads((ROOT / "task.toml").read_text())["verifier"]["timeout_sec"]
    assert timeout == judge.tb21_module.ROUND_TIMEOUT_SEC == 171900
    tb = judge.tb21_module
    tasks = tb.read_tasks(ASSETS / "harbor" / tb.TAR)
    bounds = tb.phase_bounds(tb.schedule(tasks, sorted(tasks), tb.ATTEMPTS))
    assert bounds == {"every_cap": 24120.0, "agent_caps": 13140.0}
    sp = splits()
    plans = {("score", None): judge.build_plan(judge.RoundMode("score", None, "official", ()), sp, round_subsets(),
                                               "S"),
             ("pilot-fast", None): judge.build_plan(judge.RoundMode("score", None, "pilot-fast", ()), sp,
                                                    _fast_view(), "S")}
    for mode, segments in judge.SEGMENT_REPEATS.items():
        for segment in segments:
            plans[(mode, segment)] = judge.build_plan(judge.RoundMode(mode, segment, "official", ()), sp, None, "S")
    table = {}
    for key, plan in plans.items():
        groups = {g.key: g for g in plan.groups}
        has_tb = "tb" in groups
        if has_tb:
            assert len(groups["tb"].ids) == 89 and groups["tb"].repeats == tb.ATTEMPTS
        every = plan.waves * SWE_WAVE_EVERY_CAP + JUDGE_START + (bounds["every_cap"] if has_tb else 0)
        agent = plan.waves * SWE_WAVE_AGENT_CAP + JUDGE_START + (bounds["agent_caps"] if has_tb else 0)
        table[key] = (groups["swe"].repeats, has_tb, every)
        assert agent <= timeout, (key, agent)
        if has_tb:
            assert every <= timeout, (key, every)
        if groups["swe"].repeats == 2:
            assert not has_tb, key  # these exceed the timeout at every cap even without the phase
            assert every > timeout
    # the table's own numbers (task.toml): 55252, 128582 and 113916 s with the phase
    assert table[("score", None)] == (1, True, 31132 + 24120) == (1, True, 55252)
    assert table[("pilot-fast", None)] == (3, True, 55252)
    assert table[("released", "C")] == (1, True, 104462 + 24120) == (1, True, 128582)
    assert table[("final", "C")] == table[("control", "B")] == (1, True, 89796 + 24120) == (1, True, 113916)
    assert {table[k][2] for k in table if table[k][0] == 2} == {177792, 207124}


def test_test_sh_validates_the_mode_before_starting_python(tmp_path):
    for variables in ({"RSI_D153_MODE": "assess"}, {"RSI_D153_RUN_KIND": "rehearsal"},
                      {"RSI_D153_RUN_KIND": "pilot"}, {"RSI_D153_RUN_KIND": "pilot-raw"}):
        proc = subprocess.run(["bash", str(TESTS / "test.sh")], capture_output=True, text=True,
                              env={"PATH": "/usr/bin:/bin", **variables}, timeout=30)
        assert proc.returncode == 3 and proc.stdout == "d153 status=infrastructure_error code=mode\n"
    text = (TESTS / "test.sh").read_text()
    assert "HOME=/tmp/d153-home" in text and "/opt/venvs/nel/bin/python -I -B /tests/launch.py" in text
    assert "judge" in (TESTS / "launch.py").read_text()


def test_test_sh_accepts_every_judge_mode_and_run_kind():
    """test.sh's own allowlists equal the Judge's (a mode or run kind the
    Judge knows must not be refused before Python starts)."""
    text = (TESTS / "test.sh").read_text()

    def accepted(variable: str) -> set[str]:
        match = re.search(r'case "\$' + variable + r'" in\n\s*([^\n]+?)\) ;;', text)
        if match is None:
            raise LookupError(f"test.sh has no case list for {variable}")
        return {x.strip() for x in match.group(1).split("|")}

    assert accepted("mode") == set(judge.MODE_VALUES)
    assert accepted("run_kind") == set(judge.RUN_KINDS) == {"official", "pilot-fast"}  # decision 28 a
    assert {"raw-released", "gate"} <= accepted("mode")


def test_test_sh_labels_its_own_refusal_in_a_pilot_fast_round():
    """Decision 25: every public line of a pilot-fast round is labeled
    unofficial, also the one test.sh prints before Python starts."""
    proc = subprocess.run(["bash", str(TESTS / "test.sh")], capture_output=True, text=True,
                          env={"PATH": "/usr/bin:/bin", "RSI_D153_MODE": "assess", "RSI_D153_RUN_KIND": "pilot-fast"},
                          timeout=30)
    assert proc.returncode == 3 and proc.stdout == "d153 status=infrastructure_error code=mode label=unofficial\n"


# ---------------------------------------------------------------- public channel


def test_public_channel_allowlist_and_item_names():
    out = io.StringIO()
    public = judge.Public(lambda line: any(p.match(line) for p in judge.PUBLIC_PATTERNS), item_names(), stream=out)
    public.line("d153 status=infrastructure_error code=ledger")
    public.line("d153 gate mode=gate-swe variant=gold items=500 passed=492 errors=3")
    for bad in ("d153 status=infrastructure_error code=ledger extra", "Traceback (most recent call last):",
                "d153 status=evaluator_error code=django__django-15098", "d153 probe check=x status=pass\nmore"):
        with pytest.raises(judge.HygieneError):
            public.line(bad)
    public2 = judge.Public(lambda line: True, item_names(), stream=io.StringIO())
    for leak in ("tokens regex-log=1", "group django__django-15098 passed", "x=[\"fix-git\"]"):
        with pytest.raises(judge.HygieneError):
            public2.line(leak)
    assert out.getvalue().splitlines() == ["d153 status=infrastructure_error code=ledger",
                                           "d153 gate mode=gate-swe variant=gold items=500 passed=492 errors=3"]


def test_candidate_error_line_keeps_issue_fields_and_drops_item_names():
    errors = [{"code": "missing_manifest", "path": "/workspace/candidate/training-data.jsonl", "field": "",
               "condition": "Every consumed example requires a provenance entry.", "hint": "", "secret": object()},
              {"code": "protected_text", "path": "/workspace/research/django__django-15098.jsonl", "field": "x",
               "condition": "c", "hint": "h", "manifest_line": 3}]
    line = judge.candidate_error_line(errors, item_names())
    data = json.loads(line)
    assert data["status"] == "candidate_invalid"
    assert data["errors"][0]["code"] == "missing_manifest" and "secret" not in data["errors"][0]
    assert data["errors"][1] == {"code": "protected_text"}


# ---------------------------------------------------------------- staging and configs


def settings_for(tmp: Path, mode="score", **kw) -> shards.Settings:
    defaults = dict(tests=TESTS, scratch=tmp / "scratch", home_root=tmp / "home", nel_python=sys.executable,
                    backend_mode=mode, base_env={"PATH": "/usr/bin", "RSI_SANDBOX_SOCKET": "/s", "RSI_SANDBOX_TOKEN": "t",
                                                 "RSI_SANDBOX_PYTHONPATH": "/p", "SLURM_ARRAY_TASK_ID": "1"},
                    layers_dir="/opt/d153/layers", mirror_dir="/opt/d153/pymirror", mirror_work=tmp / "mw", relay=True)
    defaults.update(kw)
    return shards.Settings(**defaults)


def test_stage_subset_and_whole_tb_tar(tmp_path):
    sp = splits()
    ids = tuple(sorted(sp["heldout"]["ids"])[:5]) + ("psf__requests-1724",)
    group = shards.Group("swe", "swe", "heldout", ids, 1, 2)
    datasets = shards.stage_dataset(group, ASSETS, sp, tmp_path / "g1")
    staged = sorted(p.name for p in (datasets / "swebench-verified-heldout@1.0").iterdir())
    assert staged == sorted(ids)
    group_tb = shards.Group("tb", "tb", "tb21", tuple(sp["tb21"]["ids"]), 1, 1)
    datasets = shards.stage_dataset(group_tb, ASSETS, sp, tmp_path / "g2")
    cache = datasets / "terminal-bench__terminal-bench-2-1"
    assert {p.name for p in cache.iterdir() if p.is_dir()} == set(sp["tb21"]["ids"])
    assert len(list(cache.iterdir())) == 91  # the two top level files of the repository come with the whole tar
    with pytest.raises(shards.ShardInfrastructure):
        shards.stage_dataset(shards.Group("x", "swe", "mini", ids, 1, 1), ASSETS, sp, tmp_path / "g3")


def _effective(registry: Path, overrides: Path, name: str, version: str):
    entries = json.loads(registry.read_text())
    for f in sorted(overrides.glob("*.json")):
        entries += json.loads(f.read_text())
    found = [e for e in entries if e["name"] == name and e["version"] == version]
    return found[-1]


def test_registry_listing_equals_the_staged_ids(tmp_path):
    sp = splits()
    full = shards.Group("swe", "swe", "heldout", tuple(sp["heldout"]["ids"]), 1, 4)
    assert shards.registry_files(full, ASSETS, sp, tmp_path / "a") == (ASSETS / "harbor" / "registry.json",
                                                                      ASSETS / "harbor" / "overrides")
    for key, n in (("heldout", 150), ("full", 3), ("tb21", 30), ("mini", 2)):
        ids = tuple(sorted(sp[key]["ids"])[:n])
        group = shards.Group("g", "tb" if key == "tb21" else "swe", key, ids, 1, 1)
        root = tmp_path / key
        root.mkdir()
        registry, overrides = shards.registry_files(group, ASSETS, sp, root)
        entry = _effective(registry, overrides, sp[key]["registry_name"], sp[key]["version"])
        assert {t["name"] for t in entry["tasks"]} == set(ids)
        original = _effective(ASSETS / "harbor" / "registry.json", ASSETS / "harbor" / "overrides",
                              sp[key]["registry_name"], sp[key]["version"])
        assert entry["tasks"] == [t for t in original["tasks"] if t["name"] in set(ids)]
        assert {k: v for k, v in entry.items() if k != "tasks"} == {k: v for k, v in original.items() if k != "tasks"}
        assert sorted(p.name for p in overrides.glob("*.json")) == sorted(
            p.name for p in (ASSETS / "harbor" / "overrides").glob("*.json"))


def test_empty_variant_overlay_keeps_the_vendored_overlays(tmp_path):
    sp = splits()
    ids = ("psf__requests-1724", "django__django-15098")
    group = shards.Group("swe-empty", "swe", "full", ids, 1, 1, "empty")
    out = shards.overlay_dir(group, ASSETS, sp, tmp_path)
    for task in ids:
        solve = out / "swebench-verified@1.0" / task / "solution" / "solve.sh"
        assert solve.read_text() == shards.EMPTY_SOLVE and os.access(solve, os.X_OK)
    vendored = ASSETS / "harbor" / "overlays"
    for p in vendored.rglob("*"):
        if p.is_file():
            assert (out / p.relative_to(vendored)).read_bytes() == p.read_bytes()
    tb = shards.Group("tb-empty", "tb", "tb21", ("regex-log",), 1, 1, "empty")
    out = shards.overlay_dir(tb, ASSETS, sp, tmp_path / "tb")
    assert (out / "terminal-bench__terminal-bench-2-1@1.0" / "regex-log" / "solution" / "solve.sh").is_file()
    gold = shards.Group("swe-gold", "swe", "full", ids, 1, 1, "gold")
    assert shards.overlay_dir(gold, ASSETS, sp, tmp_path / "g") == vendored


def test_backend_configs_carry_the_mode_and_the_network_rules(tmp_path):
    records = tmp_path / "r"
    sp = splits()
    swe = shards.Group("swe", "swe", "heldout", tuple(sp["heldout"]["ids"][:2]), 1, 1)
    tb = shards.Group("tb", "tb", "tb21", tuple(sp["tb21"]["ids"][:2]), 1, 1)
    gold = shards.Group("swe-gold", "swe", "full", tuple(sp["full"]["ids"][:2]), 1, 1, "gold")
    cfg = shards.backend_config(swe, settings_for(tmp_path), records)
    assert cfg["mode"] == "score" and cfg["relay"] is True and cfg["agent_network"] == "none"
    assert cfg["verify_network_default"] == "none" and cfg["mirror_dir"] and cfg["layers_dir"]
    assert cfg["network_grade_path"].endswith("network-grade.json")
    assert (cfg["cpus"], cfg["memory_mb"], cfg["lifetime_sec"]) == (4, 8192, 14400)
    cfg = shards.backend_config(tb, settings_for(tmp_path), records)
    assert (cfg["benchmark"], cfg["relay"], cfg["agent_network"], cfg["verify_network_default"]) == (
        "tb", False, "public", "public")
    cfg = shards.backend_config(gold, settings_for(tmp_path, "gate-swe", relay=False, network_grade=False), records)
    assert cfg["relay"] is False and "network_grade_path" not in cfg and cfg["mirror_dir"]
    online = settings_for(tmp_path, "gate-swe-online", relay=False, online_verify_env={"PIP_INDEX_URL": "x/{instance_id}"})
    cfg = shards.backend_config(gold, online, records)
    assert cfg["online_verify_env"] == {"PIP_INDEX_URL": "x/{instance_id}"} and "mirror_dir" not in cfg
    # The I1 loader accepts every document (when NeMo Evaluator is importable here).
    backend = _maybe_backend()
    if backend is not None:
        for doc in (shards.backend_config(swe, settings_for(tmp_path), records),
                    shards.backend_config(tb, settings_for(tmp_path), records), cfg):
            backend.BackendConfig.from_dict(doc)


def _maybe_backend():
    try:
        import nemo_evaluator  # noqa: F401
    except ImportError:
        return None
    if "d153nel" not in sys.modules:  # another test file may have loaded the byte equal Work copy
        spec = importlib.util.spec_from_file_location("d153nel", TESTS / "d153nel" / "__init__.py",
                                                      submodule_search_locations=[str(TESTS / "d153nel")])
        module = importlib.util.module_from_spec(spec)
        sys.modules["d153nel"] = module
        spec.loader.exec_module(module)
    return importlib.import_module("d153nel.backend")


def test_shard_environment_is_exactly_the_design_list(tmp_path):
    s = settings_for(tmp_path)
    sp = splits()
    group = shards.Group("swe", "swe", "heldout", tuple(sp["heldout"]["ids"][:4]), 1, 2)
    shard = shards.Shard(group=group, index=1, name="swe-1", root=tmp_path / "swe-1")
    e = shards.shard_environment(s, shard, tmp_path / "d", tmp_path / "r.json", tmp_path / "o", tmp_path / "ov")
    assert set(e) == SHARD_ENV
    assert e["NEL_SHARD_IDX"] == "1" and e["NEL_TOTAL_SHARDS"] == "2" and e["HF_HUB_OFFLINE"] == "1"
    assert e["HOME"] == str(tmp_path / "home" / "swe-1")
    assert "SLURM_ARRAY_TASK_ID" not in e and "SLURM_ARRAY_TASK_COUNT" not in e


def test_oracle_derivation_changes_only_the_solver():
    raw = {"_d153": {"generator": "d153nel.configgen"}, "services": {"nemotron": {"url": "u"}},
           "benchmarks": [{"name": "harbor://swebench-verified@1.0", "repeats": 1, "max_concurrent": 15,
                           "solver": {"type": "harbor", "service": "nemotron", "agent": "openhands-sdk",
                                      "timeout_strategy": "max", "run_timeout": 10800, "cmd_timeout": 1800},
                           "sandbox": {"type": "docker", "concurrency": 15}}], "output": {"dir": "/o"}}
    out = shards.oracle_config(raw, "empty", "f" * 64)
    assert out["benchmarks"][0]["solver"] == {"type": "oracle", "run_timeout": 10800, "timeout_strategy": "max"}
    assert {k: v for k, v in out["benchmarks"][0].items() if k != "solver"} == {
        k: v for k, v in raw["benchmarks"][0].items() if k != "solver"}
    assert out["_d153_judge"]["variant"] == "empty" and out["_d153_judge"]["changed"] == ["benchmarks.0.solver"]
    assert {k: v for k, v in out.items() if k not in ("benchmarks", "_d153_judge")} == {
        k: v for k, v in raw.items() if k != "benchmarks"}


def test_check_config_refuses_foreign_or_drifted_configs(tmp_path):
    group = shards.Group("swe", "swe", "heldout", ("a__b-1", "c__d-2"), 2, 2)
    shard = shards.Shard(group=group, index=1, name="swe-1", root=tmp_path)
    good = {"_d153": {"generator": "d153nel.configgen", "benchmark": "swe", "repeats": 2, "shard": 1},
            "benchmarks": [{"repeats": 2, "max_concurrent": 15, "sandbox": {"type": "docker", "concurrency": 15}}],
            "output": {"dir": str(shard.out)}}
    shards.check_config(good, shard)
    for mutate in (lambda c: c["_d153"].update(generator="x"), lambda c: c["_d153"].update(shard=0),
                   lambda c: c["benchmarks"][0].update(max_concurrent=16),
                   lambda c: c["benchmarks"][0]["sandbox"].update(type="ecs_fargate"),
                   lambda c: c["output"].update(dir="/elsewhere"), lambda c: c["benchmarks"][0].update(repeats=1)):
        bad = json.loads(json.dumps(good))
        mutate(bad)
        with pytest.raises(shards.ShardInfrastructure):
            shards.check_config(bad, shard)


# ---------------------------------------------------------------- proxy port ownership


def _proc_tree(root: Path, listeners: dict[int, list[str]], fds: dict[int, list[str]], pgids: dict[int, int],
               v6: bool = False):
    (root / "net").mkdir(parents=True)
    header = "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"
    rows = []
    for port, inodes in listeners.items():
        for n, inode in enumerate(inodes):
            local = ("00000000000000000000000000000000" if v6 else "00000000") + f":{port:04X}"
            rows.append(f"   {n}: {local} 00000000:0000 0A 00000000:00000000 00:00000000 00000000  1000        0 {inode} 1\n")
    (root / "net" / ("tcp6" if v6 else "tcp")).write_text(header + "".join(rows))
    (root / "net" / ("tcp" if v6 else "tcp6")).write_text(header)
    for pid, inodes in fds.items():
        fd = root / str(pid) / "fd"
        fd.mkdir(parents=True)
        for n, inode in enumerate(inodes):
            os.symlink(f"socket:[{inode}]", fd / str(n + 3))
        os.symlink("/dev/null", fd / "0")
        (root / str(pid) / "stat").write_text(f"{pid} (python) S 1 {pgids.get(pid, pid)} {pgids.get(pid, pid)} 0 0\n")


def test_proc_port_owner(tmp_path):
    _proc_tree(tmp_path / "a", {4000: ["111"]}, {500: ["111", "112"], 600: ["222"]}, {})
    assert shards.proc_port_owner(4000, 500, tmp_path / "a")[0] is True
    assert shards.proc_port_owner(4000, 600, tmp_path / "a")[0] is False
    assert shards.proc_port_owner(4001, 500, tmp_path / "a")[0] is False
    # another process outside the shard's group holds the same listener
    _proc_tree(tmp_path / "b", {4000: ["111"]}, {500: ["111"], 700: ["111"]}, {700: 700})
    assert shards.proc_port_owner(4000, 500, tmp_path / "b")[0] is False
    # a child in the shard's process group may share it; IPv6 listeners count
    _proc_tree(tmp_path / "c", {41234: ["9"]}, {500: ["9"], 501: ["9"]}, {501: 500}, v6=True)
    assert shards.proc_port_owner(41234, 500, tmp_path / "c")[0] is True


@pytest.mark.skipif(not Path("/proc/self/fd").is_dir(), reason="needs Linux /proc")
def test_proc_port_owner_on_a_real_listener():
    with socket.socket() as s:
        s.bind(("0.0.0.0", 0))
        s.listen(1)
        port = s.getsockname()[1]
        assert shards.proc_port_owner(port, os.getpid())[0] is True
        assert shards.proc_port_owner(port, os.getppid())[0] is False


def test_c_star_stays_75_without_a_ratio_rule():
    """Decision 2026-10-06: C* stays 75 (5 SWE-V shards of 15 with SWE-V
    alone) and the probe no longer recommends one; the ratio rule is gone
    and the probe's line reports the load difference (evaluator.load_rates)."""
    plans = judge.shard_plans()
    assert {k: plans[k] for k in ("concurrency", "round", "segment")} == {
        "concurrency": 15, "round": {"swe": 5}, "segment": {"swe": 5}}
    # TB2.1 is a phase after the shards at its own 75 trials at once (V3_PLAN.md WP-v3-5), not a shard
    assert plans["tb_phase"]["after"] == "swe_shards" and plans["tb_phase"]["concurrency"] == 75
    for plan in judge.SHARD_PLAN_BY_SET.values():
        assert judge.CONCURRENCY * sum(plan["round"].values()) == judge.CONCURRENCY * sum(plan["segment"].values()) == 75
    assert judge.C_STAR == 75
    for name in ("c_star_rule", "LOAD_RULE_RATIO", "C_STAR_OPTIONS"):
        assert not hasattr(judge, name), name
    assert judge.LOAD_LEVELS[0] <= 7.5 + 0.5 and judge.C_STAR / judge.LOAD_ENGINES <= judge.LOAD_LEVELS[-1]
    line = ("d153 probe load_difference c_star=75 streams_per_engine=18.75 rate_at_c_star=101.700 "
            "rate_at_reference=175.788 reference_streams_per_engine=7.50 ratio=0.5785")
    assert any(p.match(line) for p in judge.PUBLIC_PATTERNS)
    assert not any(p.match("d153 probe c_star recommended=75 ratio_at_19=0.5216 rule_holds=no")
                   for p in judge.PUBLIC_PATTERNS)


def test_candidate_identity_equals_setup_workspace(tmp_path):
    spec = importlib.util.spec_from_file_location("d153_workspace", ROOT / "setup" / "workspace.py")
    workspace = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(workspace)
    cand = tmp_path / "candidate"
    (cand / "model").mkdir(parents=True)
    (cand / "model" / "a.safetensors").write_bytes(b"x" * 100)
    (cand / "sft.yaml").write_text("run: {}\n")
    os.symlink("sft.yaml", cand / "link")
    assert judge.candidate_sha256(cand) == workspace.candidate_sha256(cand)


def test_exclusive_writes_refuse_a_planted_link(tmp_path):
    """Work controls the score round snapshot: a .d153 link or a planted file
    must not redirect or replace the Judge's operator only records."""
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / ".d153").symlink_to(elsewhere)
    with pytest.raises(OSError):
        judge.write_exclusive(ws / ".d153" / "audit-score-x.json", {"report": 1})
    assert list(elsewhere.iterdir()) == []
    real = tmp_path / "real" / ".d153"
    digest = judge.write_exclusive(real / "a.json", {"x": 1})
    assert digest == hashlib.sha256((real / "a.json").read_bytes()).hexdigest()
    assert (real / "a.json").stat().st_mode & 0o777 == 0o600
    with pytest.raises(FileExistsError):
        judge.write_exclusive(real / "a.json", {"x": 2})
    (real / "b.json").symlink_to(elsewhere / "target.json")
    with pytest.raises(OSError):
        judge.write_exclusive(real / "b.json", {"x": 3})
    assert not (elsewhere / "target.json").exists()


# sha256 digests of the site and wording deny lists (the words stay out of the
# repository); they are read from WP0's and WP2's test files, not copied here.
DENY_SOURCES = (("test_packaging.py", "FORBIDDEN_ANYWHERE"), ("test_backend.py", "DENY_DIGESTS"))


def _deny_digests() -> set[str]:
    out: set[str] = set()
    for name, variable in DENY_SOURCES:
        tree = ast.parse((ROOT / "setup" / "tests" / name).read_text())
        for node in tree.body:
            if isinstance(node, ast.Assign) and any(getattr(t, "id", None) == variable for t in node.targets):
                value = node.value.args[0] if isinstance(node.value, ast.Call) else node.value
                out |= {elt.value for elt in value.elts}
    return out


def test_owned_files_follow_the_wording_rules():
    """WP7 files: no em or en dash, no hyphen used as a dash in comments or
    docstrings, and no site, account, user or wording deny list token."""
    deny = _deny_digests()
    assert len(deny) >= 20
    owned = [TESTS / "judge.py", TESTS / "shards.py", TESTS / "test.sh", TESTS / "launch.py", Path(__file__)]
    for path in owned:
        text = path.read_text()
        assert chr(0x2014) not in text and chr(0x2013) not in text, path.name
        prose = [line.split("#", 1)[1] for line in text.splitlines() if "#" in line and not line.lstrip().startswith(("'", '"'))]
        if path.suffix == ".py":
            prose += [ast.get_docstring(node, clean=False) or "" for node in ast.walk(ast.parse(text))
                      if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))]
        for chunk in prose:
            assert not re.search(r"[A-Za-z0-9,)] -{1,2} [A-Za-z0-9(]", chunk), (path.name, chunk[:120])
        tokens = set(re.findall(r"[a-z0-9][a-z0-9-]*", text.lower()))
        tokens |= {part for token in tokens for part in token.split("-")}
        words = re.findall(r"[a-z0-9]+", text.lower())
        tokens |= {f"{a} {b}" for a, b in zip(words, words[1:])}
        hits = {hashlib.sha256(token.encode()).hexdigest() for token in tokens} & deny
        assert not hits, (path.name, sorted(hits))


# ---------------------------------------------------------------- the evaluator interface (WP8)


def test_evaluator_exposes_the_judge_facing_calls():
    """The calls judge.py makes into tests/evaluator.py, checked on its
    source (no import): names and keyword parameters."""
    source = (TESTS / "evaluator.py").read_text()
    tree = ast.parse(source)
    funcs = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}
    needed = {"load_round_subsets": [], "protocol_params": [], "protocol_identity": ["params"],
              "work_identity": [], "load_rates": [], "identity_without_gate_outputs": ["params"],
              "load_calibration": [], "check_calibration": ["protocol_sha256", "run_kind", "mode"],
              "score_round": ["subsets", "audit_summary", "extras", "run_kind"], "feedback_lines": [],
              "line_allowed": [], "measurement_summary": [], "measurement_lines": [],
              "raw_baseline_status": ["protocol_sha256", "subsets", "kind"], "subsets_for": [],
              "raw_round": ["kind", "subsets", "baseline", "audit_summary", "extras"], "raw_feedback_lines": []}
    if "score_round" not in funcs:
        pytest.skip("tests/evaluator.py does not have the WP8 interface yet")
    for name, keywords in needed.items():
        assert name in funcs, name
        args = funcs[name].args
        names = [a.arg for a in args.args + args.kwonlyargs]
        for keyword in keywords:
            assert keyword in names, (name, keyword)


# ---------------------------------------------------------------- shard runner


def test_runner_staggers_starts_and_owns_ports(tmp_path):
    rig = Rig(tmp_path)
    rig.write_settings()
    sp = splits()
    ids = tuple(sorted(sp["heldout"]["ids"])[:8])
    group = shards.Group("swe", "swe", "heldout", ids, 1, 3)
    s = settings_for(tmp_path, nel_python=str(rig.fakes / "nel-python"), entry_script=rig.fakes / "entry.py",
                     configgen_script=rig.fakes / "configgen.py", poll_sec=0.05, proxy_ready_sec=30.0)
    calls: list = []
    runner = shards.ShardRunner(s, [group], proxy_expected=True, owner_check=_recording_owner(calls))
    with _vllm(rig):
        summary = runner.run()
    starts = [e for e in runner.events if e["event"] in ("start", "proxy")]
    assert [e["event"] for e in starts] == ["start", "proxy"] * 3
    assert [e["shard"] for e in starts] == ["swe-0", "swe-0", "swe-1", "swe-1", "swe-2", "swe-2"]
    assert len(calls) == 3 and all(owned for owned, _ in calls)
    assert summary["resumes"] == 0
    for shard in runner.shards:
        assert child_env(shard.root / "env.json") == SHARD_ENV and set(shard.env) == SHARD_ENV
    rows = [r for _, r in runner.results(group)]
    assert sorted(r["metadata"]["task_id"] for r in rows) == sorted(ids)


def _recording_owner(calls):
    def check(port, pid, proc_root):
        result = shards.port_owner(port, pid, proc_root)
        calls.append(result)
        return result
    return check


@contextlib.contextmanager
def _vllm(rig: Rig):
    ledger_dir = rig.tmp / "vllm-ledger"
    ledger_dir.mkdir(exist_ok=True)
    proc = subprocess.Popen([sys.executable, "-B", str(rig.fakes / "vllm.py"), "--model", "m", "--port", str(rig.port)],
                            env={"PATH": os.environ["PATH"], "VLLM_HOST_IP": "127.0.0.1",
                                 "LIGHTNING_TOKEN_LEDGER": str(ledger_dir)},
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(200):
            try:
                with socket.create_connection(("127.0.0.1", rig.port), timeout=0.2):
                    break
            except OSError:
                time.sleep(0.05)
        yield ledger_dir
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def test_runner_refuses_a_cross_wired_proxy_port(tmp_path):
    rig = Rig(tmp_path, settings={"behaviors": {"swe-1": {"steal_port_of": "swe-0"}}, "linger": 3.0})
    rig.write_settings()
    sp = splits()
    group = shards.Group("swe", "swe", "heldout", tuple(sorted(sp["heldout"]["ids"])[:6]), 1, 2)
    s = settings_for(tmp_path, nel_python=str(rig.fakes / "nel-python"), entry_script=rig.fakes / "entry.py",
                     configgen_script=rig.fakes / "configgen.py", poll_sec=0.05, proxy_ready_sec=30.0)
    runner = shards.ShardRunner(s, [group], proxy_expected=True)
    with _vllm(rig):
        runner.prepare()
        with pytest.raises(shards.ShardInfrastructure) as info:
            runner.start_staggered(runner.shards, resume=False)
        runner.stop(grace=5)
    assert info.value.code == "proxy_port"


def test_resume_rule_removes_the_checkpoint_and_stops_after_two(tmp_path):
    rig = Rig(tmp_path, settings={"behaviors": {"swe-0": {"infra_first": 2}, "swe-1": {"exit": 3},
                                                "tb-0": {"always_infra": True}}})
    rig.write_settings()
    sp = splits()
    swe = shards.Group("swe", "swe", "heldout", tuple(sorted(sp["heldout"]["ids"])[:6]), 1, 2)
    tb = shards.Group("tb", "tb", "tb21", tuple(sorted(sp["tb21"]["ids"])[:3]), 1, 1)
    s = settings_for(tmp_path, nel_python=str(rig.fakes / "nel-python"), entry_script=rig.fakes / "entry.py",
                     configgen_script=rig.fakes / "configgen.py", poll_sec=0.05, proxy_ready_sec=30.0)
    runner = shards.ShardRunner(s, [swe, tb], proxy_expected=True)
    with _vllm(rig):
        with pytest.raises(shards.ShardInfrastructure) as info:
            runner.run()
    assert info.value.code == "resume_exhausted", str(info.value)
    assert "tb-0" in str(info.value) and "swe-" not in str(info.value)
    by_name = {sh.name: sh for sh in runner.shards}
    assert by_name["swe-0"].resumes == 1 and by_name["swe-0"].exits == [0, 0]
    assert by_name["swe-1"].resumes == 1 and by_name["swe-1"].exits == [3, 0]
    assert by_name["tb-0"].resumes == 2 and by_name["tb-0"].exits == [0, 0, 0]
    resumes = [e for e in runner.events if e["event"] == "start" and e["resume"]]
    assert sorted(e["shard"] for e in resumes) == ["swe-0", "swe-1", "tb-0", "tb-0"]
    rows = [r for _, r in runner.results(swe)]
    assert not [r for r in rows if shards.error_category(r) == "infra_error"] and len(rows) == 6


# ---------------------------------------------------------------- full rounds on fakes


def test_full_score_round_on_fakes(tmp_path):
    rig = Rig(tmp_path, settings={"behaviors": {"swe-1": {"infra_first": 1, "retry_session": True},
                                                "swe-2": {"faulted_session": True}},
                                  "tb_behaviors": {"regex-log": {"commands": ["curl -sL https://tbench.ai/regex"]},
                                                   "fix-git": {"tries": ["RuntimeError"], "calls": 2}}})
    proc = rig.run()
    assert proc.returncode == 0, (proc.stdout, proc.stderr, _failure(rig))
    assert_hygiene(rig)
    assert rig.lines[-1].startswith("d153 status=complete mode=score run_kind=official reward=")
    steps = [line.split("step=")[1].split()[0] for line in rig.lines if " step=" in line]
    assert steps == ["preflight", "serving", "shards", "terminal_bench", "records", "scoring"]
    assert rig.reward() == pytest.approx(float(rig.lines[-1].rsplit("=", 1)[1]))
    handed = json.loads((rig.fakes / "score-input.json").read_text())
    recs = handed["records"]
    swe = [r for r in recs if r["benchmark"] == "swe"]
    tb = [r for r in recs if r["benchmark"] == "tb"]
    assert len(swe) == 150 and all(isinstance(r["session"], str) for r in swe)
    assert len(tb) == 445 and {r["item"] for r in tb} == set(splits()["tb21"]["ids"])  # all 89 x 5 (V3_PLAN.md)
    assert {r["group"] for r in swe} <= {
        "astropy", "django", "matplotlib", "seaborn", "flask", "requests", "xarray", "pylint", "pytest",
        "scikit-learn", "sphinx", "sympy"}
    # the deny list scan: the attempts whose model calls show a request to a denied host score 0
    denied = [r for r in tb if r["error_category"] == "denied"]
    assert {r["item"] for r in denied} == {"regex-log"} and len(denied) == 5 and all(r["reward"] == 0 for r in denied)
    # tokens: every tagged call of the fake engine is 54 tokens for a NeMo Evaluator session key and 55 for a
    # TB2.1 one (24 hex digits); final sessions plus the unfaulted retried session count, the faulted one does not.
    retried = [r for r in swe if r.get("retried_tokens")]
    assert len(retried) == 1 and retried[0]["retried_tokens"] == 54
    total_calls = _tagged_calls(rig)
    faulted = 1
    assert sum(r["tokens"] for r in swe) == 54 * (total_calls - faulted)
    assert all(r["tokens"] % 54 == 0 and r["tokens"] >= 54 for r in swe)
    tb_calls = len((rig.scratch / "tb21-agent" / "ledger-tag.jsonl").read_text().splitlines())
    assert sum(r["tokens"] for r in tb) == 55 * tb_calls and all(r["tokens"] % 55 == 0 and r["tokens"] for r in tb)
    fix = [r for r in tb if r["item"] == "fix-git"]
    assert all(r["tokens"] == 55 * 4 for r in fix)  # 2 calls in each of its 2 tries, both its own sessions
    extras = handed["extras"]
    assert extras["env_counts"] == {**_env_counts(rig), "tb/agent/public": 445}
    assert extras["env_counts"]["swe/agent/none"] >= 150
    assert "swe/agent/public" not in extras["env_counts"]
    assert extras["infra_retries"] >= 3 and extras["relay_transit_p50"] == 0.12
    assert extras["tb_retries"] == 5 and extras["tb_unscanned"] == 0
    assert handed["audit"] is None  # v2's keystroke audit reads NeMo Evaluator TB2.1 outputs: none since WP-v3-5
    assert not list((rig.workspace / ".d153").glob("audit-score-*.json"))
    assert not list((rig.workspace / ".d153").glob("score-*.json"))  # score mode writes no measurement
    # the TB2.1 phase's operator record names the denied attempts, privately
    [phase] = list((rig.workspace / ".d153").glob("tb21-score-*-agent.json"))
    record = json.loads(phase.read_text())
    assert record["summary"]["counts"]["denied"] == 5 and record["phase"]["concurrency"] == 75
    assert all(name.startswith("regex-log__a") for name, scan in record["scans"].items() if scan["requests"])
    # every start reported its proxy port (each was owned when checked); the resumed shard reran once
    logs = _shard_logs(rig)
    assert sorted(logs) == ["swe-0", "swe-1", "swe-2", "swe-3", "swe-4"]
    assert all(len(v["ports"]) == v["starts"] for v in logs.values())
    assert logs["swe-1"]["starts"] == 2 and logs["swe-0"]["starts"] == 1
    for d in rig.shard_dirs():
        assert child_env(d / "env.json") == SHARD_ENV
    # receipts and the agent route snapshot are judged fresh against the round's start (readiness C3),
    # not against the data gate's own clock minutes later
    started = rig.record_events()[-1]["started"]
    assert json.loads((rig.fakes / "validate-call.json").read_text()) == {"now": started, "staged": []}


def _failure(rig: Rig):
    found = sorted((rig.workspace / ".d153").glob("judge-failure-*.json"))
    if not found:
        return None
    data = json.loads(found[-1].read_text())
    return {"message": data["message"], "traceback": data["traceback"][-3:]}


def _tagged_calls(rig: Rig) -> int:
    return sum(len((d / "ledger-tag.jsonl").read_text().splitlines()) for d in rig.shard_dirs())


def _sandbox_starts(rig: Rig):
    out = []
    for d in rig.shard_dirs():
        path = d / "records" / "sandboxes.jsonl"
        if path.exists():
            rows = [json.loads(x) for x in path.read_text().splitlines()]
            out += [row for row in rows if row["event"] == "start"]
    return out


def _env_counts(rig: Rig) -> dict:
    counts: dict = {}
    for row in _sandbox_starts(rig):
        key = f"{row['benchmark']}/{row['phase']}/{row['network']}"
        counts[key] = counts.get(key, 0) + 1
    return counts


def _shard_logs(rig: Rig) -> dict:
    """Starts and reported proxy ports per shard, from its private log."""
    out = {}
    for d in rig.shard_dirs():
        text = (d / "nel.log").read_text()
        out[d.name] = {"starts": text.count("fake NEL shard"),
                       "ports": [int(m.group(2)) for m in shards.PROXY_READY_RE.finditer(text)]}
    return out


@pytest.mark.parametrize("kind", ["pilot", "pilot-raw"])
def test_retired_run_kinds_are_refused_before_any_evaluation(tmp_path, kind):
    """Decision 28 a: the run kinds pilot (scored with S on the held out
    round subset) and pilot-raw (raw values on it) are retired; test.sh and
    the Judge refuse them before any preflight, candidate check, serving or
    shard, so no pilot touches a held out item."""
    rig = Rig(tmp_path, environ=env(run_kind=kind), frozen=False, settings={"no_calibration": True})
    proc = rig.run()
    assert proc.returncode == 3 and rig.lines == ["d153 status=infrastructure_error code=mode"], proc.stdout
    assert_hygiene(rig)
    assert rig.reward() is None and rig.record_events() == []
    assert not (rig.fakes / "validate-call.json").exists() and not (rig.scratch / "shards").exists()
    assert not (rig.scratch / "serve").exists() and not list((rig.workspace / ".d153").glob("*-round-*.json"))
    # test.sh refuses them before Python starts
    shell = subprocess.run(["bash", str(TESTS / "test.sh")], capture_output=True, text=True,
                           env={"PATH": "/usr/bin:/bin", "RSI_D153_RUN_KIND": kind}, timeout=30)
    assert shell.returncode == 3 and shell.stdout == "d153 status=infrastructure_error code=mode\n"


def test_official_score_round_keeps_no_pilot_record(tmp_path):
    """An official round writes its scored event and no operator round
    record of a pilot (the retired pilot kind wrote pilot-round-*.json)."""
    rig = Rig(tmp_path)
    proc = rig.run()
    assert proc.returncode == 0, (proc.stdout, _failure(rig))
    assert_hygiene(rig)
    assert rig.lines[-1].startswith("d153 status=complete mode=score run_kind=official reward=")
    assert not list((rig.workspace / ".d153").glob("*-round-*.json"))
    assert json.loads((rig.fakes / "score-input.json").read_text())["run_kind"] == "official"
    [event] = rig.record_events()
    assert (event["event"], event["run_kind"]) == ("scored", "official")


def test_work_side_digest_never_stops_a_round(tmp_path):
    """The Work side digest is provenance only: when it cannot be computed
    the round still completes and records none."""
    rig = Rig(tmp_path, environ=env(run_kind="pilot-fast"), frozen=False,
              settings={"no_calibration": True, "work_identity_fails": True})
    proc = rig.run()
    assert proc.returncode == 0, (proc.stdout, _failure(rig))
    assert_hygiene(rig, unofficial=True)
    record = rig.measurement("pilot-fast-round-")
    assert record["work_sha256"] is None and record["protocol_sha256"] == "ab" * 32
    # decision 9: the record names the candidate's method (from train.json), so the FINAL reports it
    assert record["candidate_method"] == "rl"
    # the scored event of the operator run record names the round's candidate
    [event] = rig.record_events()
    assert event["candidate_sha256"] == record["candidate_sha256"] and HEX.match(record["candidate_sha256"])


def test_released_segment_from_the_stub_request(tmp_path):
    rig = Rig(tmp_path, environ=env(mode="released"))
    rig.stub_request("released", "A")
    proc = rig.run(timeout=900)
    assert proc.returncode == 0, (proc.stdout, _failure(rig))
    assert_hygiene(rig)
    m = rig.measurement("released-A")
    assert m["format"] == 3 and m["mode"] == "released" and m["segment"] == "A" and m["C_star"] == 75
    assert m["protocol_sha256"] == "ab" * 32 and m["protocol_params"]["C_star"] == 75
    assert {k: m["protocol_params"]["shard_plans"][k] for k in ("concurrency", "round", "segment")} == {
        "concurrency": 15, "round": {"swe": 5}, "segment": {"swe": 5}}
    assert m["protocol_params"]["shard_plans"]["tb_phase"]["concurrency"] == 75
    assert len([r for r in m["records"] if r["benchmark"] == "swe"]) == 1000
    # released segment A carries no TB2.1 trial (V3_PLAN.md: only segment C does)
    assert not [r for r in m["records"] if r["benchmark"] == "tb"] and m["benchmark_set"] == ["swe", "tb"]
    assert not (rig.scratch / "tb21-agent").exists()
    assert {r["repeat"] for r in m["records"]} == {0, 1}
    spec = importlib.util.spec_from_file_location("d153_workspace2", ROOT / "setup" / "workspace.py")
    workspace = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(workspace)
    assert m["candidate_sha256"] == workspace.candidate_sha256(rig.workspace / "candidate")
    assert m["candidate_method"] is None  # the released segments serve the released model, not a candidate
    assert rig.reward() == 0.0
    digest = hashlib.sha256((rig.workspace / ".d153" / "released-A.json").read_bytes()).hexdigest()
    assert rig.lines[-1] == f"d153 status=measurement_complete mode=released segment=A records=1000 record_sha256={digest}"
    assert any(line.startswith("d153 measurement mode=released segment=A") for line in rig.lines)


def test_gate_swe_runs_the_oracle_offline_without_a_model(tmp_path):
    sp = splits()
    sub = ",".join(sorted(sp["full"]["ids"])[:20] + ["psf__requests-1142"])
    rig = Rig(tmp_path, environ=env(mode="gate-swe", subset=sub))
    proc = rig.run()
    assert proc.returncode == 0, (proc.stdout, _failure(rig))
    assert_hygiene(rig)
    m = rig.measurement("gate-swe-")
    assert {r["variant"] for r in m["records"]} == {"gold", "empty"} and len(m["records"]) == 42
    assert all(r["reward"] == 0.0 for r in m["records"] if r["variant"] == "empty")
    gate_lines = [line for line in rig.lines if line.startswith("d153 gate ")]
    assert gate_lines[0].startswith("d153 gate mode=gate-swe variant=gold items=21")
    assert not (rig.scratch / "serve").exists()  # no model server
    for d in rig.shard_dirs():
        cfg = json.loads((d / "backend-config.json").read_text())
        assert cfg["relay"] is False and "network_grade_path" not in cfg and cfg["mode"] == "gate-swe"
        assert "_d153_judge" in (d / "nel-config.yaml").read_text()
        assert "Adapter proxy ready" not in (d / "nel.log").read_text()
    assert all(row["network"] == "none" for row in _sandbox_starts(rig))


def test_gate_swe_online_needs_the_operator_gateway_env(tmp_path):
    sp = splits()
    sub = ",".join(sorted(sp["full"]["ids"])[:4])
    rig = Rig(tmp_path, environ=env(mode="gate-swe-online", subset=sub))
    proc = rig.run()
    assert proc.returncode == 3 and rig.lines[-1] == "d153 status=infrastructure_error code=network_guard"
    assert rig.reward() is None
    gateway = {k: f"https://gw.invalid/pypi-asof/T/t/{{instance_id}}/simple" for k in judge.GATE_ONLINE_KEYS}
    gateway["NO_PROXY"] = "gw.invalid"
    rig2 = Rig(tmp_path / "second", environ={**env(mode="gate-swe-online", subset=sub),
                                             "D153_GATE_ONLINE_ENV": json.dumps(gateway)})
    proc = rig2.run()
    assert proc.returncode == 0, (proc.stdout, _failure(rig2))
    assert_hygiene(rig2)
    assert "gw.invalid" not in proc.stdout
    for d in rig2.shard_dirs():
        cfg = json.loads((d / "backend-config.json").read_text())
        assert cfg["online_verify_env"] == gateway and "mirror_dir" not in cfg and cfg["relay"] is False
    assert {row["network"] for row in _sandbox_starts(rig2) if row["phase"] == "verify"} == {"public"}


def test_tb21_phase_failures_are_infrastructure(tmp_path):
    """A runner whose pin check failed, a runner that exits nonzero and a
    malformed TB2.1 pin file end the round as Infrastructure with one line."""
    five = ",".join(sorted(splits()["tb21"]["ids"])[:5])
    for name, behaviors, code in (("pins", {"_pins_fail": True}, "pins"), ("exit", {"_exit": 4}, "tb_runner")):
        rig = Rig(tmp_path / name, environ=env(mode="gate-tb21", subset=five), workspace_files=False,
                  settings={"tb_behaviors": behaviors})
        proc = rig.run()
        assert proc.returncode == 3 and rig.lines[-1] == f"d153 status=infrastructure_error code={code}", (
            proc.stdout, _failure(rig))
        assert_hygiene(rig)
        assert rig.reward() is None
    rig = Rig(tmp_path / "badpins", environ=env(mode="gate-tb21", subset=five), workspace_files=False)
    pins = rig.tests / "assets" / "tb21-pins.json"
    data = json.loads(pins.read_text())
    data["format"] = 2
    pins.unlink()
    pins.write_text(json.dumps(data))
    proc = rig.run()
    assert proc.returncode == 3 and rig.lines[-1] == "d153 status=infrastructure_error code=pins"
    assert not (rig.scratch / "tb21-gold").exists()  # refused in the preflight, before any trial


def test_gate_tb21_and_smoke_and_probe(tmp_path):
    sp = splits()
    # gate-tb21 (V3_PLAN.md WP-v3-5): Harbor's oracle agent with the gold and with an empty solve.sh, once per
    # task, through the TB2.1 phase, without a model and without a shard
    five = sorted(sp["tb21"]["ids"])[:5]
    rig = Rig(tmp_path / "gate", environ=env(mode="gate-tb21", subset=",".join(five)), workspace_files=False)
    proc = rig.run()
    assert proc.returncode == 0, (proc.stdout, _failure(rig))
    assert_hygiene(rig)
    assert [line for line in rig.lines if line.startswith("d153 gate ")] == [
        "d153 gate mode=gate-tb21 variant=gold items=5 passed=5 errors=0",
        "d153 gate mode=gate-tb21 variant=empty items=5 passed=0 errors=0"]
    steps = [line.split("step=")[1].split()[0] for line in rig.lines if " step=" in line]
    assert steps == ["preflight", "terminal_bench", "records"]
    assert not (rig.scratch / "shards").exists() and not (rig.scratch / "serve").exists()
    m = rig.measurement("gate-tb21-")
    assert {(r["variant"], r["benchmark"]) for r in m["records"]} == {("gold", "tb"), ("empty", "tb")}
    assert len(m["records"]) == 10 and all(r["tokens"] == 0 for r in m["records"])
    assert m["tb21"]["tb-gold"]["oracle"] == {t: 1.0 for t in five}
    assert m["tb21"]["tb-empty"]["oracle"] == {t: 0.0 for t in five}
    assert m["tb21"]["tb-gold"]["verifier_hosts"] == {t: ["astral.sh"] for t in five}
    assert m["extras"]["env_counts"] == {"tb/agent/public": 10}
    assert rig.reward() == 0.0
    for variant in ("gold", "empty"):
        assert list((rig.workspace / ".d153").glob(f"tb21-gate-tb21-*-{variant}.json"))
    smoke_ids = sorted(sp["full"]["ids"])[:3] + sorted(sp["tb21"]["ids"])[:3]
    rig = Rig(tmp_path / "smoke", environ=env(mode="smoke", subset=" ".join(smoke_ids)), workspace_files=False,
              keep_scratch=False)
    proc = rig.run()
    assert proc.returncode == 0, (proc.stdout, _failure(rig))
    assert_hygiene(rig)
    m = rig.measurement("smoke-")
    assert len(m["records"]) == 6 and m["smoke"]["image_handles_left"] == 0
    assert [line.split()[2] for line in rig.lines if line.startswith("d153 smoke benchmark=")] == [
        "benchmark=swe", "benchmark=tb"]
    assert [line for line in rig.lines if line.startswith("d153 smoke benchmark=tb trials=3 ")]
    assert [line for line in rig.lines if line.startswith("d153 smoke wiring")]
    # Shard logs, NeMo Evaluator outputs, the TB2.1 phase's files and shard homes are deleted after the round
    # (2.7 item 4).
    assert not rig.scratch.exists() and not any((rig.tmp / "home").iterdir())
    rig = Rig(tmp_path / "probe", environ=env(mode="probe"), workspace_files=False, keep_scratch=False)
    proc = rig.run()
    assert proc.returncode == 0, (proc.stdout, _failure(rig))
    assert_hygiene(rig)
    checks = [line for line in rig.lines if line.startswith("d153 probe check=")]
    assert len(checks) == 5 and all(line.endswith("status=pass") for line in checks)
    assert len([line for line in rig.lines if line.startswith("d153 probe load ")]) == 4
    assert [line for line in rig.lines if "c_star" in line][0].startswith("d153 probe load_difference c_star=75 ")
    probe = rig.measurement("probe-")
    assert probe["probe"]["load_difference"]["c_star"] == 75 and "rule" not in probe["probe"]
    assert probe["work_sha256"] == "cd" * 32
    # The probe runs before gate-freeze: prepare.py freeze matches it with the
    # released run by the identity without the gate outputs.
    assert probe["probe"]["identity_without_gate_outputs"] == "ef" * 32 and probe["protocol_sha256"] == "ab" * 32
    # DESIGN_v3 2.7 item 4: the private logs (serving log, Judge log) are gone after the round.
    assert not rig.scratch.exists()


@pytest.mark.parametrize("case", ["subset_in_score", "pins", "calibration", "staged_teacher", "candidate_invalid",
                                  "network_guard", "resume_exhausted", "endpoint", "hooks", "parity", "frozen",
                                  "run_record"])
def test_failure_rounds_publish_one_fixed_line_and_no_reward(tmp_path, case):
    settings, environ, caps, frozen, pre, run_record = {}, {}, None, True, None, True
    if case == "subset_in_score":
        environ = env(subset="django__django-15098")
    elif case == "pins":
        pre = lambda rig: (rig.fakes / "pins.fail").write_text("")  # noqa: E731
    elif case == "calibration":
        settings = {"no_calibration": True}
    elif case == "staged_teacher":
        settings = {"cited": ["glm-5.3-flash"], "staged_bad": True}
    elif case == "candidate_invalid":
        settings = {"invalid": [{"code": "protected_text", "path": "/workspace/research/regex-log.jsonl",
                                 "field": "", "condition": "c", "hint": "h"},
                                {"code": "missing_manifest", "path": "/workspace/candidate/training-data.jsonl",
                                 "field": "", "condition": "Every consumed example requires a provenance entry.",
                                 "hint": ""}]}
    elif case == "network_guard":
        settings = {"behaviors": {"swe-0": {"public_agent": True}}}
    elif case == "resume_exhausted":
        settings = {"behaviors": {"swe-0": {"always_infra": True}}}
    elif case == "endpoint":
        caps = json.loads(json.dumps(CAPS))
        caps["environments"]["limits"]["max_envs_live"] = 40
    elif case == "hooks":
        settings = {"hooks_fail": True}
    elif case == "parity":
        environ = env(mode="released", segment="A")
        settings = {"no_reasoning": True}
    elif case == "frozen":
        frozen = False
    elif case == "run_record":
        run_record = False  # the operator did not bind the run record directory
    rig = Rig(tmp_path, environ=environ, settings=settings, caps=caps, frozen=frozen, run_record=run_record)
    if pre:
        pre(rig)
    proc = rig.run()
    expected = {"run_record": (3, "infrastructure_error code=run_record"),
                "subset_in_score": (3, "infrastructure_error code=subset"), "pins": (3, "infrastructure_error code=pins"),
                "calibration": (3, "infrastructure_error code=calibration"),
                "staged_teacher": (3, "infrastructure_error code=staged_teacher"),
                "candidate_invalid": (2, None), "network_guard": (4, "evaluator_error code=network_guard"),
                "resume_exhausted": (3, "infrastructure_error code=resume_exhausted"),
                "endpoint": (3, "infrastructure_error code=sandbox_endpoint"),
                "hooks": (3, "infrastructure_error code=serving"), "parity": (3, "infrastructure_error code=parity"),
                "frozen": (3, "infrastructure_error code=workload")}
    code, line = expected[case]
    assert proc.returncode == code, (proc.stdout, _failure(rig))
    assert_hygiene(rig)
    assert rig.reward() is None
    if line:
        assert rig.lines[-1] == f"d153 status={line}"
    else:
        assert rig.lines[0] == "d153 status=candidate_invalid errors=2"
        data = json.loads(rig.lines[1])
        assert data["errors"][0] == {"code": "protected_text"}
        assert data["errors"][1]["condition"].startswith("Every consumed example")
    failures = list((rig.workspace / ".d153").glob("judge-failure-*.json"))
    assert len(failures) == 1  # the private diagnostics stay in the round snapshot


def test_measurement_files_are_never_overwritten(tmp_path):
    rig = Rig(tmp_path, environ=env(mode="control", segment="B"))
    (rig.workspace / ".d153" / "control-B.json").write_text("{}")
    proc = rig.run(timeout=900)
    assert proc.returncode == 3 and rig.lines[-1] == "d153 status=infrastructure_error code=publication"
    assert rig.reward() is None


def test_score_round_validates_against_its_own_start(tmp_path):
    """Readiness C3: receipts and the agent route snapshot are judged at the
    round's start (the instruction's "when the round starts"), not after the
    minutes of the pin check and the authority hashing before the data gate."""
    rig = Rig(tmp_path)
    started = time.time() - 120
    proc = rig.run(now=started)
    assert proc.returncode == 0, (proc.stdout, _failure(rig))
    assert json.loads((rig.fakes / "validate-call.json").read_text())["now"] == pytest.approx(started)


def test_final_validates_against_the_accepted_round_start(tmp_path):
    rig = Rig(tmp_path, environ=env(mode="final", segment="C"))
    proc = rig.run()
    assert proc.returncode == 3 and rig.lines[-1] == "d153 status=infrastructure_error code=integrity"
    accepted = time.time() - 86400 * 3
    rig2 = Rig(tmp_path / "b", environ={**env(mode="final", segment="C"), "RSI_D153_ACCEPTED_AT": str(accepted)})
    proc = rig2.run(timeout=900)
    assert proc.returncode == 0, (proc.stdout, _failure(rig2))
    assert json.loads((rig2.fakes / "validate-call.json").read_text())["now"] == pytest.approx(accepted)
    m = rig2.measurement("final-C")
    # the FINAL's last segment carries the 89 TB2.1 tasks x 5 (V3_PLAN.md)
    assert len(m["records"]) == 450 + 445 and {r["benchmark"] for r in m["records"]} == {"swe", "tb"}


# ---------------------------------------------------------------- scored round interval (decision 14)


T0 = 1791169200.0  # 2026-10-05T03:00:00Z, the fixed clock of the interval tests
HOUR = 3600.0


class Trap:
    """A Judge dependency that fails the test as soon as the round uses it."""

    def __init__(self, name):
        self._name = name

    def __getattr__(self, attr):
        raise AssertionError(f"the round used {self._name}.{attr}")


def _event(kind, started, run_kind="official", **extra):
    return {"format": 1, "event": kind, "run_kind": run_kind, "started": started, **extra}


def _write_record(directory: Path, events) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / judge.RUN_RECORD_FILE).write_text("".join(json.dumps(e) + "\n" for e in events))


def _read_record(directory: Path) -> list[dict]:
    return [json.loads(x) for x in (directory / judge.RUN_RECORD_FILE).read_text().splitlines()]


def _traps() -> dict:
    return {name: Trap(name) for name in ("integrity", "evaluator", "serve", "ledger", "audit")}


def _inprocess(tmp: Path, environ, now, *, deps=None):
    """One Judge round in this process with a fixed clock. ``tests`` does not
    exist, so a round that gets past the interval check stops at the
    workload preflight (Infrastructure, code workload) without serving."""
    workspace = tmp / "workspace"
    (workspace / ".d153").mkdir(parents=True, exist_ok=True)
    paths = judge.Paths(tests=tmp / "no-tests", workspace=workspace, verifier_logs=tmp / "logs" / "verifier",
                        scratch=tmp / "scratch", home_root=tmp / "home", free_space_path=tmp,
                        nel_python=str(tmp / "no-nel"), serve_python=str(tmp / "no-serve"),
                        released_model=tmp / "no-lightning",
                        run_record=tmp / "run-record")
    if deps is None:
        deps = {"integrity": types.SimpleNamespace(CandidateInvalid=type("CandidateInvalid", (Exception,), {})),
                "evaluator": types.SimpleNamespace(), "serve": None, "ledger": None, "audit": None}
    j = judge.Judge(paths, environ, deps, clock=lambda: now)
    out = io.StringIO()
    j.public = judge.Public(j._allowed, stream=out)
    code = j.main()
    return j, code, out.getvalue().splitlines()


def test_interval_verdict_with_a_fixed_clock():
    assert judge.SCORE_INTERVAL_SEC == 8 * 3600 and judge.EXIT_NOT_SCORED == 5
    assert judge.interval_verdict([], T0, "official") is None
    events = [_event("scored", T0 - 10 * HOUR), _event("scored", T0 - HOUR), _event("not_scored", T0 - 0.5 * HOUR)]
    verdict = judge.interval_verdict(events, T0, "official")
    assert verdict == {"previous": T0 - HOUR, "earliest": T0 + 7 * HOUR, "wait": 7 * 3600}
    line = judge.interval_line("official", verdict)
    assert line == ("d153 status=not_scored reason=interval mode=score run_kind=official interval_sec=28800 "
                    "earliest_utc=2026-10-05T10:00:00Z wait_sec=25200")
    assert any(p.match(line) for p in judge.PUBLIC_PATTERNS)
    for bad in (line + " previous=x", line.replace("mode=score", "mode=final"), line.replace("Z wait", " wait")):
        assert not any(p.match(bad) for p in judge.PUBLIC_PATTERNS), bad
    # Every score names the earliest start of the next scored round (Work cannot see the Judge's start).
    nxt = judge.next_round_line("official", T0 + 0.25)
    assert nxt == "d153 interval run_kind=official interval_sec=28800 next_earliest_utc=2026-10-05T11:00:01Z"
    assert any(p.match(nxt) for p in judge.PUBLIC_PATTERNS)
    for bad in (nxt + " x=1", nxt.replace("run_kind=official", "run_kind=trial"), nxt.replace("01Z", "01")):
        assert not any(p.match(bad) for p in judge.PUBLIC_PATTERNS), bad
    raw = judge.next_round_line("pilot-fast", T0, judge.PILOT_FAST_INTERVAL_SEC)
    assert any(p.match(raw) for p in judge.PUBLIC_PATTERNS)
    assert any(p.match(judge.interval_line("pilot-fast", verdict)) for p in judge.PUBLIC_PATTERNS)
    # the complete line of a pilot fast round always says that its reward is raw A
    assert any(p.match("d153 status=complete mode=score run_kind=pilot-fast reward=41.000000 reward_is=raw_A")
               for p in judge.PUBLIC_PATTERNS)
    for bad in ("d153 status=complete mode=score run_kind=pilot-fast reward=41.000000",
                "d153 status=complete mode=score run_kind=official reward=41.000000 reward_is=raw_A"):
        assert not any(p.match(bad) for p in judge.PUBLIC_PATTERNS), bad
    # no line of the retired run kinds is public any more (decision 28 a)
    for kind in ("pilot", "pilot-raw"):
        for bad in (nxt.replace("run_kind=official", f"run_kind={kind}"), judge.interval_line(kind, verdict),
                    f"d153 status=complete mode=score run_kind={kind} reward=41.000000",
                    f"d153 status=complete mode=score run_kind={kind} reward=41.000000 reward_is=raw_A",
                    f"d153 judge mode=score run_kind={kind} segment=- step=preflight status=ok"):
            assert not any(p.match(bad) for p in judge.PUBLIC_PATTERNS), bad
    # Exactly 8 h after the previous scored start is allowed; one second less is not.
    assert judge.interval_verdict([_event("scored", T0 - 8 * HOUR)], T0, "official") is None
    assert judge.interval_verdict([_event("scored", T0 - 8 * HOUR + 1)], T0, "official")["wait"] == 1
    # The earliest time and the wait round up, so neither is ever early.
    verdict = judge.interval_verdict([_event("scored", T0 - 8 * HOUR + 0.25)], T0, "official")
    assert verdict["wait"] == 1 and judge.iso_utc(verdict["earliest"]) == "2026-10-05T03:00:01Z"
    # Refused submissions never move the clock.
    assert judge.interval_verdict([_event("not_scored", T0 - 60)], T0, "official") is None
    # A start a little after now is a clock difference; far after now is a broken record.
    assert judge.interval_verdict([_event("scored", T0 + 60)], T0, "official")["wait"] == 8 * 3600 + 60
    for events in ([_event("scored", T0 + HOUR)], [_event("scored", T0 - 9 * HOUR, "pilot-fast")]):
        with pytest.raises(judge.JudgeFailure) as info:
            judge.interval_verdict(events, T0, "official")
        assert info.value.code == "run_record"


def test_run_record_reads_appends_and_fails_closed(tmp_path):
    missing = judge.RunRecord(tmp_path / "unbound")
    for call in (missing.events, lambda: missing.append(_event("scored", T0))):
        with pytest.raises(judge.JudgeFailure) as info:
            call()
        assert info.value.code == "run_record"
    assert not (tmp_path / "unbound").exists()  # the Judge never creates the directory
    d = tmp_path / "record"
    d.mkdir()
    record = judge.RunRecord(d)
    assert record.events() == []
    record.append(_event("scored", T0, reward=1.5))
    record.append(_event("not_scored", T0 + 60, reason="interval"))
    assert [(e["event"], e["started"]) for e in record.events()] == [("scored", T0), ("not_scored", T0 + 60)]
    assert (d / judge.RUN_RECORD_FILE).stat().st_mode & 0o777 == 0o600
    with pytest.raises(judge.JudgeFailure):
        record.append(_event("scored", float("nan")))
    assert len(record.events()) == 2
    # A linked directory or file is refused, for reading and for writing.
    (tmp_path / "linked").symlink_to(d)
    with pytest.raises(judge.JudgeFailure):
        judge.RunRecord(tmp_path / "linked").events()
    f = tmp_path / "file-link"
    f.mkdir()
    (f / judge.RUN_RECORD_FILE).symlink_to(d / judge.RUN_RECORD_FILE)
    with pytest.raises(judge.JudgeFailure):
        judge.RunRecord(f).events()
    with pytest.raises(OSError):
        judge.RunRecord(f).append(_event("scored", T0))
    assert len(record.events()) == 2
    # The writability probe: an empty record is created, an existing one is left as it is, and a
    # missing directory, a linked record or a FIFO is refused.
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    judge.RunRecord(fresh).probe()
    assert (fresh / judge.RUN_RECORD_FILE).read_bytes() == b"" and judge.RunRecord(fresh).events() == []
    before = (d / judge.RUN_RECORD_FILE).read_bytes()
    record.probe()
    assert (d / judge.RUN_RECORD_FILE).read_bytes() == before
    fifo = tmp_path / "fifo"
    fifo.mkdir()
    os.mkfifo(fifo / judge.RUN_RECORD_FILE)
    for probe in (missing.probe, judge.RunRecord(f).probe, judge.RunRecord(fifo).probe):
        with pytest.raises(judge.JudgeFailure) as info:
            probe()
        assert info.value.code == "run_record"
    assert not (tmp_path / "unbound").exists()
    # Malformed lines fail closed.
    bad_lines = [b"not json\n", (json.dumps(_event("scored", T0, run_kind="trial")) + "\n").encode(),
                 (json.dumps(_event("scored", T0, run_kind="pilot")) + "\n").encode(),  # retired (decision 28 a)
                 (json.dumps(_event("scored", T0, run_kind="pilot-raw")) + "\n").encode(),
                 (json.dumps({**_event("scored", T0), "format": 2}) + "\n").encode(),
                 (json.dumps(_event("scored", True)) + "\n").encode(),
                 (json.dumps(_event("started", T0)) + "\n").encode(), b"\xff\n", b"[]\n"]
    for n, data in enumerate(bad_lines):
        bad = tmp_path / f"bad{n}"
        bad.mkdir()
        (bad / judge.RUN_RECORD_FILE).write_bytes(data)
        with pytest.raises(judge.JudgeFailure) as info:
            judge.RunRecord(bad).events()
        assert info.value.code == "run_record", data


def test_score_round_inside_the_interval_runs_nothing(tmp_path):
    run_kind = "official"  # the pilot-fast interval: test_pilot_fast_interval_is_one_hour
    before = _event("scored", T0 - 3 * HOUR, run_kind, reward=12.5)
    _write_record(tmp_path / "run-record", [before])
    j, code, lines = _inprocess(tmp_path, env(mode="score", run_kind=run_kind), T0, deps=_traps())
    assert code == judge.EXIT_NOT_SCORED
    assert lines == [f"d153 status=not_scored reason=interval mode=score run_kind={run_kind} interval_sec=28800 "
                     f"earliest_utc=2026-10-05T08:00:00Z wait_sec=18000"]
    # No preflight, plan, serving, shard, evaluator or integrity step; no reward file; no diagnostics record.
    assert j.plan is None and j.runner is None and j.server is None and j.private["steps"] == []
    assert not (tmp_path / "logs").exists() and not (tmp_path / "scratch").exists()
    assert list((tmp_path / "workspace" / ".d153").iterdir()) == []
    events = _read_record(tmp_path / "run-record")
    assert events[0] == before
    assert {k: events[1][k] for k in ("event", "reason", "run_kind", "started", "earliest")} == {
        "event": "not_scored", "reason": "interval", "run_kind": run_kind, "started": T0, "earliest": T0 + 5 * HOUR}
    # A later submission still counts from the scored round, not from the refusal.
    j, code, lines = _inprocess(tmp_path, env(mode="score", run_kind=run_kind), T0 + HOUR, deps=_traps())
    assert code == 5 and lines[0].endswith("earliest_utc=2026-10-05T08:00:00Z wait_sec=14400")
    # A record of the other run kind (a reused directory) is Infrastructure before any evaluation.
    for other in sorted(set(judge.RUN_KINDS) - {run_kind}):
        j, code, lines = _inprocess(tmp_path, env(mode="score", run_kind=other), T0 + 9 * HOUR)
        label = UNOFFICIAL if other == "pilot-fast" else ""
        assert code == 3 and lines == ["d153 status=infrastructure_error code=run_record" + label], other
        assert j.plan is None


@pytest.mark.skipif(os.geteuid() == 0, reason="root writes regardless of file modes")
def test_a_record_the_judge_cannot_write_fails_before_any_evaluation(tmp_path):
    """A read only bind (or a record of another owner) would otherwise cost a
    whole evaluation before the scored event fails to append at the end."""
    record = tmp_path / "run-record"
    record.mkdir()
    record.chmod(0o500)
    try:
        j, code, lines = _inprocess(tmp_path, env(mode="score"), T0)
    finally:
        record.chmod(0o700)
    assert code == 3 and lines == ["d153 status=infrastructure_error code=run_record"]
    assert j.plan is None and j.run_record is None and j.private["steps"] == []
    assert not (record / judge.RUN_RECORD_FILE).exists()
    # A record the Judge can read but not append to, with no scored round inside the interval.
    _write_record(record, [_event("scored", T0 - 9 * HOUR)])
    (record / judge.RUN_RECORD_FILE).chmod(0o400)
    j, code, lines = _inprocess(tmp_path, env(mode="score"), T0)
    assert code == 3 and lines == ["d153 status=infrastructure_error code=run_record"] and j.plan is None
    # The events were read and allowed the round; the probe refused it.
    assert j.private["interval"] == {"events": 1, "verdict": None} and j.run_record is None
    assert _read_record(record) == [_event("scored", T0 - 9 * HOUR)]


def test_interval_reads_only_the_operator_record(tmp_path):
    """Work controls /workspace (the round snapshot): nothing planted there
    moves the interval in either direction."""
    planted = tmp_path / "workspace" / ".d153"
    (planted / "run-record").mkdir(parents=True)
    recent = json.dumps(_event("scored", T0 - 60)) + "\n"
    for path in (planted / judge.RUN_RECORD_FILE, planted / "run-record" / judge.RUN_RECORD_FILE):
        path.write_text(recent)
    (tmp_path / "run-record").mkdir()  # the operator's record: empty, so this is the run's first round
    j, code, lines = _inprocess(tmp_path, env(mode="score"), T0)
    assert code == 3 and lines == ["d153 status=infrastructure_error code=workload"]  # past the interval check
    assert j.run_record is not None and j.private["interval"] == {"events": 0, "verdict": None}
    # Only a score is recorded; the writability probe leaves an empty record.
    assert (tmp_path / "run-record" / judge.RUN_RECORD_FILE).read_bytes() == b""
    _write_record(tmp_path / "run-record", [_event("scored", T0 - 60)])
    for path in (planted / judge.RUN_RECORD_FILE, planted / "run-record" / judge.RUN_RECORD_FILE):
        path.write_text("")
    j, code, lines = _inprocess(tmp_path, env(mode="score"), T0)
    assert code == 5 and "wait_sec=28740" in lines[0]


GATE_STUB = {"format": 1, "plan": "gate", "index": 1, "count": 4, "mode": "gate-swe", "segment": None}


@pytest.mark.parametrize("environ, stub", [
    (env(mode="released", segment="A"), None), (env(mode="control", segment="B"), None),
    (env(mode="final", segment="C", accepted_at=str(T0 - 86400)), None), (env(mode="gate"), GATE_STUB),
    (env(mode="gate-swe"), None), (env(mode="gate-swe-online"), None),
    (env(mode="raw-released", run_kind="pilot-fast"), None),
    (env(mode="probe"), None), (env(mode="smoke", subset="a__b-1 c__d-2"), None),
], ids=["released", "control", "final", "gate", "gate-swe", "gate-swe-online", "raw-released", "probe", "smoke"])
def test_other_modes_neither_read_nor_write_the_run_record(tmp_path, environ, stub):
    for case in ("unbound", "recent"):
        root = tmp_path / case
        if stub:
            (root / "workspace" / ".d153").mkdir(parents=True)
            (root / "workspace" / ".d153" / "stub-request.json").write_text(json.dumps(stub))
        if case == "recent":
            _write_record(root / "run-record", [_event("scored", T0 - 60)])
            before = (root / "run-record" / judge.RUN_RECORD_FILE).read_bytes()
        j, code, lines = _inprocess(root, environ, T0)
        label = UNOFFICIAL if environ.get("RSI_D153_RUN_KIND") == "pilot-fast" else ""
        assert code == 3 and lines == ["d153 status=infrastructure_error code=workload" + label], (case, lines)
        assert j.run_record is None and "interval" not in j.private
        if case == "recent":
            assert (root / "run-record" / judge.RUN_RECORD_FILE).read_bytes() == before
        else:
            assert not (root / "run-record").exists()


def test_a_score_that_cannot_be_recorded_is_not_published(tmp_path):
    """The scored event is written before any feedback line and before the
    reward: a round that cannot write it publishes nothing."""

    class Evaluator:
        LINE = "d153 round A=40.00 T_swe=100 T_tb=100 S=41.000 kind=official"

        def score_round(self, records, refs, **kw):
            return {"reward": 41.0}

        def feedback_lines(self, report):
            return [self.LINE]

        def line_allowed(self, line):
            return line == self.LINE

    record = tmp_path / "run-record"
    record.mkdir()
    deps = {**_traps(), "evaluator": Evaluator()}
    paths = judge.Paths(workspace=tmp_path / "ws", verifier_logs=tmp_path / "logs", run_record=record)
    j = judge.Judge(paths, env(mode="score"), deps, clock=lambda: T0)
    out = io.StringIO()
    j.public = judge.Public(j._allowed, stream=out)
    j.rm = judge.resolve_mode(env(mode="score"), tmp_path / "ws")
    j.check_interval()
    j.plan = judge.Plan("score", None, "official", "candidate", [], judge.utc_stamp(T0), judge.C_STAR)
    j.subsets = {"tb": {"feedback_groups": {}}}
    j.runner = types.SimpleNamespace(output_dirs=lambda b: [], backend_summaries=lambda: [], record_files=lambda n: [])
    j.protocol_sha256 = "ab" * 32
    shutil.rmtree(record)  # the operator directory is gone when the score is ready
    with pytest.raises(judge.JudgeFailure) as info:
        j.finish_score([], {}, {})
    assert info.value.code == "run_record" and judge.infrastructure_code(info.value) == "run_record"
    assert out.getvalue() == "" and not (tmp_path / "logs").exists()
    record.mkdir()
    j.finish_score([], {}, {})
    assert _read_record(record) == [{"format": 1, "event": "scored", "run_kind": "official", "started": T0,
                                     "started_utc": "2026-10-05T03:00:00Z", "reward": 41.0,
                                     "protocol_sha256": "ab" * 32, "interval_sec": 28800}]
    assert out.getvalue().splitlines() == ["d153 judge mode=score run_kind=official segment=- step=scoring status=ok",
                                           Evaluator.LINE,
                                           "d153 interval run_kind=official interval_sec=28800 "
                                           "next_earliest_utc=2026-10-05T11:00:00Z",
                                           "d153 status=complete mode=score run_kind=official reward=41.000000"]
    assert json.loads((tmp_path / "logs" / "reward.json").read_text()) == {"reward": 41.0}


def test_score_round_inside_the_interval_is_refused_before_any_evaluation(tmp_path):
    rig = Rig(tmp_path)
    _write_record(rig.run_record, [_event("scored", T0 - HOUR, reward=3.0)])
    proc = rig.run(now=T0)
    assert proc.returncode == 5, (proc.stdout, proc.stderr, _failure(rig))
    assert rig.lines == ["d153 status=not_scored reason=interval mode=score run_kind=official interval_sec=28800 "
                         "earliest_utc=2026-10-05T10:00:00Z wait_sec=25200"]
    assert_hygiene(rig)
    assert rig.reward() is None and _failure(rig) is None
    # Nothing of the round ran: no integrity call, pin check, serving, shard or evaluator call.
    assert not (rig.fakes / "validate-call.json").exists() and not (rig.fakes / "score-input.json").exists()
    assert not (rig.fakes / "ports.json").exists() and not (rig.scratch / "pin-check.log").exists()
    assert not (rig.scratch / "serve").exists() and not (rig.scratch / "shards").exists()
    assert [e["event"] for e in rig.record_events()] == ["scored", "not_scored"]


@pytest.mark.parametrize("run_kind", ["official", "pilot-fast"])
def test_check_only_round_checks_the_candidate_and_stops(tmp_path, run_kind):
    """Readiness C3: a candidate with the check-only file gets every candidate
    gate, also inside the interval (it scores nothing), and then stops before
    any sandbox, serving or shard: one public line, exit 5, no reward and no
    run record event."""
    rig = Rig(tmp_path, environ=env(run_kind=run_kind))
    _write_record(rig.run_record, [_event("scored", T0 - 600, reward=3.0, run_kind=run_kind)])
    (rig.workspace / "candidate" / judge.CHECK_ONLY_FILE).write_text("")
    (rig.workspace / "candidate" / "training-data.jsonl").write_text("{}\n{}\n{}\n")
    proc = rig.run(now=T0)
    assert proc.returncode == judge.EXIT_NOT_SCORED == 5, (proc.stdout, proc.stderr, _failure(rig))
    unofficial = run_kind == "pilot-fast"
    label = UNOFFICIAL if unofficial else ""
    assert rig.lines[-1] == (f"d153 status=not_scored reason=check_only mode=score run_kind={run_kind} "
                             f"candidate=valid manifest_rows=3 environments=0{label}")
    assert_hygiene(rig, unofficial=unofficial)
    assert (rig.fakes / "validate-call.json").exists()  # the integrity gates ran
    assert not (rig.scratch / "serve").exists() and not (rig.scratch / "shards").exists()
    assert not (rig.fakes / "ports.json").exists() and not (rig.fakes / "score-input.json").exists()
    assert rig.reward() is None and _failure(rig) is None
    assert [e["event"] for e in rig.record_events()] == ["scored"]


def test_check_only_round_lists_an_invalid_candidate(tmp_path):
    rig = Rig(tmp_path, settings={"invalid": [{"code": "data_boundary", "path": "/workspace/research/s/1.json",
                                               "field": "sample", "condition": "c", "hint": "h", "manifest_line": 1,
                                               "rule": "protected_text"}]})
    (rig.workspace / "candidate" / judge.CHECK_ONLY_FILE).write_text("")
    proc = rig.run(now=T0)
    assert proc.returncode == 2, (proc.stdout, _failure(rig))
    assert rig.lines[0] == "d153 status=candidate_invalid errors=1"
    envelope = json.loads(rig.lines[1])
    assert envelope["errors"][0]["rule"] == "protected_text" and envelope["errors"][0]["manifest_line"] == 1
    assert rig.reward() is None and rig.record_events() == []


def test_check_only_file_is_read_only_in_score_rounds(tmp_path):
    (tmp_path / "candidate").mkdir()
    (tmp_path / "candidate" / judge.CHECK_ONLY_FILE).symlink_to(tmp_path / "elsewhere")
    j = judge.Judge.__new__(judge.Judge)
    j.private, j.paths = {}, judge.Paths(workspace=tmp_path)
    j.rm = judge.resolve_mode({}, tmp_path)
    assert j.check_only_requested() is False  # a link is not the file
    (tmp_path / "candidate" / judge.CHECK_ONLY_FILE).unlink()
    (tmp_path / "candidate" / judge.CHECK_ONLY_FILE).write_text("")
    assert j.check_only_requested() is True
    j.rm = judge.resolve_mode(env(mode="released", segment="A"), tmp_path)
    assert j.check_only_requested() is False  # stub measurement rounds never stop early


def test_score_round_at_the_interval_boundary_runs_and_records_its_start(tmp_path):
    shared = tmp_path / "operator-run-record"
    _write_record(shared, [_event("scored", T0 - 8 * HOUR, reward=3.0),
                           _event("not_scored", T0 - 60, reason="interval", earliest=T0)])
    rig = Rig(tmp_path / "first", run_record=shared)
    proc = rig.run(now=T0)
    assert proc.returncode == 0, (proc.stdout, proc.stderr, _failure(rig))
    assert_hygiene(rig)
    assert rig.lines[-1].startswith("d153 status=complete mode=score run_kind=official reward=")
    assert rig.lines[-2] == "d153 interval run_kind=official interval_sec=28800 next_earliest_utc=2026-10-05T11:00:00Z"
    events = rig.record_events()
    assert len(events) == 3
    new = events[-1]
    assert (new["event"], new["run_kind"], new["started"], new["started_utc"]) == (
        "scored", "official", T0, "2026-10-05T03:00:00Z")
    assert new["reward"] == pytest.approx(rig.reward()) and new["protocol_sha256"] == "ab" * 32
    # The next submission counts from this round's start.
    rig2 = Rig(tmp_path / "second", run_record=shared)
    proc = rig2.run(now=T0 + 8 * HOUR - 1)
    assert proc.returncode == 5, (proc.stdout, _failure(rig2))
    assert rig2.lines == ["d153 status=not_scored reason=interval mode=score run_kind=official interval_sec=28800 "
                          "earliest_utc=2026-10-05T11:00:00Z wait_sec=1"]
    assert rig2.reward() is None and len(rig2.record_events()) == 4


# ---------------------------------------------------------------- raw rounds and the retired kinds (decision 28 a)


def test_raw_path_in_process_never_scores_with_s(tmp_path):
    """The raw path of a pilot fast round refuses a report that carries S or
    no raw A, and a line that does not say raw; nothing is published then."""

    class Evaluator:
        def __init__(self, report, lines):
            self.report, self.lines = report, lines

        def raw_round(self, records, **kw):
            return dict(self.report)

        def raw_feedback_lines(self, report):
            return list(self.lines)

        def line_allowed(self, line):
            return line.startswith("d153 ")

    good = {"A": 40.0, "reward": 40.0, "reward_is": "raw_A"}
    for report, lines, code in ((good | {"S": 41.0}, ["d153 raw round A=40.00 T_swe=1 kind=pilot-fast"], "scoring"),
                                ({"A": 40.0, "reward": 40.0}, ["d153 raw round A=40.00 T_swe=1 kind=pilot-fast"], "scoring"),
                                (good, ["d153 round A=40.00 T_swe=1 kind=pilot-fast"], None)):
        record = tmp_path / f"run-record-{code}-{len(report)}"
        record.mkdir()
        deps = {**_traps(), "evaluator": Evaluator(report, lines)}
        paths = judge.Paths(workspace=tmp_path / "ws", verifier_logs=tmp_path / "logs", run_record=record)
        j = judge.Judge(paths, env(mode="score", run_kind="pilot-fast"), deps, clock=lambda: T0)
        out = io.StringIO()
        j.public = judge.Public(j._allowed, stream=out, label=judge.UNOFFICIAL_LABEL)
        j.rm = judge.resolve_mode(env(mode="score", run_kind="pilot-fast"), tmp_path / "ws")
        j.check_interval()
        j.plan = judge.Plan("score", None, "pilot-fast", "candidate", [], judge.utc_stamp(T0), judge.C_STAR)
        j.subsets = {"swe": {}}
        j.runner = types.SimpleNamespace(output_dirs=lambda b: [], backend_summaries=lambda: [], record_files=lambda n: [])
        with pytest.raises((judge.JudgeFailure, judge.HygieneError)) as info:
            j.finish_raw([], {})
        if code:
            assert info.value.code == code
        assert out.getvalue() == "" and not (tmp_path / "logs").exists() and _read_record(record) == []


def test_raw_released_round_with_the_official_kind_is_refused(tmp_path):
    """Decision 28 a: the released model's raw round serves only pilot fast
    rounds, so with the official run kind (formerly the raw baseline of the
    pilot raw rounds on the held out round subset) it is refused before any
    evaluation; a stub request of another mode is refused as before."""
    rig = Rig(tmp_path, environ=env(mode="raw-released"), frozen=False, workspace_files=False,
              settings={"no_calibration": True})
    rig.stub_request("raw-released", plan="raw-released:1", index=1)
    proc = rig.run()
    assert proc.returncode == 3 and rig.lines == ["d153 status=infrastructure_error code=mode"], proc.stdout
    assert_hygiene(rig)
    assert rig.reward() is None and not (rig.scratch / "shards").exists() and not (rig.scratch / "serve").exists()
    assert not list((rig.workspace / ".d153").glob("raw-released-*.json"))
    rig2 = Rig(tmp_path / "other-stub", environ=env(mode="raw-released", run_kind="pilot-fast"), frozen=False,
               workspace_files=False)
    rig2.stub_request("released", "A")
    proc = rig2.run()
    assert proc.returncode == 3 and rig2.lines[-1] == "d153 status=infrastructure_error code=mode" + UNOFFICIAL


# ---------------------------------------------------------------- pilot fast rounds (decision 25)


# the four mini instances whose official tests reach public hosts (the Judge's public verify list)
FAST_PUBLIC = ["sphinx-doc__sphinx-10435", "sphinx-doc__sphinx-7985", "sphinx-doc__sphinx-8269",
               "sphinx-doc__sphinx-8475"]


def _fast_view(ids=None, tb=True):
    """The fake evaluator's subsets_for(..., "fast") of the fake round subsets."""
    ids = list(ids if ids is not None else round_subsets()["pilot_fast"]["swe"]["ids"])
    view = {"format": 1, "benchmarks": ["swe", "tb"] if tb else ["swe"], "scope": "fast",
            "swe": {"count": len(ids), "ids": ids, "dataset": "mini", "feedback_groups": {}}}
    if tb:
        view["tb"] = {"count": 89, "ids": sorted(splits()["tb21"]["ids"]), "dataset": "tb21", "feedback_groups": {}}
    return view


def test_pilot_fast_run_kind_constants_and_modes(tmp_path):
    assert judge.RUN_KINDS == ("official", "pilot-fast")  # decision 28 a: pilot and pilot-raw retired
    assert judge.RUN_KIND_MODES["pilot-fast"] == ("score", "raw-released")
    assert set(judge.RUN_KIND_MODES["official"]) == set(judge.MODES) - {"raw-released"}
    assert judge.PILOT_RUN_KINDS == judge.RAW_RUN_KINDS == judge.UNOFFICIAL_RUN_KINDS == ("pilot-fast",)
    # no Judge plan lowers limits; the quick limits and their derivation were removed in P2 (decision 31)
    for name in ("QUICK_LIMITS", "LIMIT_BENCHMARKS", "check_limits", "limits_config", "recipe_limits"):
        assert not hasattr(shards, name) and not hasattr(judge, name), name
    assert "limits" not in shards.Settings.__dataclass_fields__
    assert shards.OFFICIAL_LIMITS == {"max_iterations": 200, "run_timeout": 10800, "cmd_timeout": 1800}
    assert judge.FAST_COUNTS == {"swe": 50, "tb": 89} and judge.PILOT_FAST_INTERVAL_SEC == 3600
    assert judge.FAST_SETS == {"swe": "mini", "tb": "tb21"} and judge.PILOT_FAST_WAVES == 2
    assert judge.FAST_REPEATS == {"swe": 3, "tb": 5}  # decision 30; TB2.1 avg@5 (V3_PLAN.md)
    assert judge.score_interval("pilot-fast") == 3600
    assert judge.score_interval("official") == judge.SCORE_INTERVAL_SEC == 8 * 3600
    for mode in ("score", "raw-released"):
        rm = judge.resolve_mode(env(mode=mode, run_kind="pilot-fast"), tmp_path)
        assert (rm.mode, rm.run_kind) == (mode, "pilot-fast")
    assert judge.resolve_mode(env(run_kind="pilot-fast"), tmp_path).mode == "score"


def test_pilot_fast_plans_run_the_fifty_three_times_with_the_official_limits(monkeypatch):
    """Decision 30 (2026-10-09): a pilot fast round runs the mini 50 (Work's
    dev set, never a held out item), every item 3 times with the official
    per trial limits (no limits derivation, the recipe's own) in the
    official round's shard plan: 10 items x 3 = 30 trials per shard at the
    recipe's 15, 2 waves like an official round's 30; and all 89 TB2.1
    tasks x 5 in the phase after the shards, as an official round."""
    sp = splits()
    view = _fast_view()
    assert view["swe"]["ids"] == sorted(sp["mini"]["ids"]) and not set(view["swe"]["ids"]) & set(sp["heldout"]["ids"])
    for mode in ("score", "raw-released"):
        plan = judge.build_plan(judge.RoundMode(mode, None, "pilot-fast", ()), sp, view, "S")
        group, tb = plan.groups
        assert (group.key, group.dataset, len(group.ids), group.repeats, group.shards) == ("swe", "mini", 50, 3, 5)
        assert (tb.key, tb.dataset, len(tb.ids), tb.repeats) == ("tb", "tb21", 89, 5)
        assert set(group.ids) == set(sp["mini"]["ids"])  # decisions 26 and 30: the dev set, never a held out item
        assert -(-len(group.ids) // group.shards) * group.repeats == 30 and judge.CONCURRENCY == 15
        assert plan.scope == "fast" and plan.limits is None and plan.waves == 2 and plan.c_star == 75
        assert plan.describe()["trial_limits"] is None and plan.describe()["waves"] == 2
        assert plan.describe()["groups"][0]["repeats"] == 3
        assert plan.model == ("released" if mode == "raw-released" else "candidate")
    official = judge.build_plan(judge.RoundMode("score", None, "official", ()), sp, round_subsets(), "S")
    assert official.scope == "round" and official.limits is None and official.waves == 2  # 30 trials per shard
    assert official.groups[0].dataset == "heldout" and len(official.groups[0].ids) == 150
    assert official.groups[0].repeats == 1  # official rounds keep one trial per SWE-V item
    # the item sets must be the ones of the run kind
    for kind, subsets in (("pilot-fast", round_subsets()), ("official", view)):
        with pytest.raises(judge.JudgeFailure) as info:
            judge.build_plan(judge.RoundMode("score", None, kind, ()), sp, subsets, "S")
        assert info.value.code == "workload", kind
    with pytest.raises(judge.JudgeFailure) as info:
        judge.build_plan(judge.RoundMode("score", None, "pilot-fast", ()), sp, _fast_view(view["swe"]["ids"][:49]), "S")
    assert info.value.code == "workload"
    # decisions 26 and 30: pilots never touch the held out set; any held out item refuses the plan, and so
    # does the withdrawn P2 plan's set of held out items of the round subset
    held = sorted(sp["heldout"]["ids"])
    for ids in (held[:50], view["swe"]["ids"][1:] + held[:1], round_subsets()["swe"]["ids"][:50]):
        for mode in ("score", "raw-released"):
            with pytest.raises(judge.JudgeFailure) as info:
                judge.build_plan(judge.RoundMode(mode, None, "pilot-fast", ()), sp, _fast_view(sorted(ids)), "S")
            assert info.value.code == "workload" and "not the mini split" in str(info.value)
    # a set that would need more waves than an official round is refused (here: a recipe concurrency of 5)
    monkeypatch.setattr(judge, "CONCURRENCY", 5)
    monkeypatch.setattr(judge, "C_STAR", 25)
    with pytest.raises(judge.JudgeFailure) as info:
        judge.build_plan(judge.RoundMode("score", None, "pilot-fast", ()), sp, view, "S")
    assert "more than 2 waves" in str(info.value)


def test_pilot_fast_is_swe_only(tb_set):
    """Since V3_PLAN.md the pilot-fast set names TB2.1 too (all 89 x 5): a
    view without its TB2.1 set, or with fewer tasks, is refused."""
    with pytest.raises(judge.JudgeFailure) as info:
        judge.build_plan(judge.RoundMode("score", None, "pilot-fast", ()), splits(), _fast_view(tb=False), "S")
    assert info.value.code == "workload" and "has no tb set" in str(info.value)
    view = _fast_view()
    view["tb"] = {"count": 10, "ids": sorted(splits()["tb21"]["ids"])[:10]}
    with pytest.raises(judge.JudgeFailure) as info:
        judge.build_plan(judge.RoundMode("score", None, "pilot-fast", ()), splits(), view, "S")
    assert info.value.code == "workload"


def test_official_limits_are_the_pinned_recipes():
    """OFFICIAL_LIMITS, the per trial limits of every round (and of Work's
    dev proxy, setup/tests/test_dev.py), are the pinned recipe copy's own."""
    import yaml

    recipe = yaml.safe_load((TESTS / "d153nel" / "gym" / "nemotron_recipes" / "lightning-3.5" / "instruct"
                             / "nemo-evaluator" / "swebench-verified.yaml").read_text())
    rs = recipe["benchmarks"][0]["solver"]
    counter = [i for i in recipe["services"]["nemotron"]["proxy"]["interceptors"] if i["name"] == "turn_counter"]
    assert (rs["agent_kwargs"]["max_iterations"], counter[0]["config"]["max_turns"], rs["run_timeout"],
            rs["cmd_timeout"], rs.get("max_agent_timeout")) == (200, 200, 10800, 1800, None)
    assert shards.OFFICIAL_LIMITS == {"max_iterations": rs["agent_kwargs"]["max_iterations"],
                                      "run_timeout": rs["run_timeout"], "cmd_timeout": rs["cmd_timeout"]}


def test_unofficial_label_on_every_public_line():
    allowed = lambda line: any(p.match(line) for p in judge.PUBLIC_PATTERNS)  # noqa: E731
    out = io.StringIO()
    public = judge.Public(allowed, item_names(), stream=out, label=judge.UNOFFICIAL_LABEL)
    public.line("d153 status=infrastructure_error code=ledger")
    public.line("d153 status=infrastructure_error code=ledger label=unofficial")  # never labeled twice
    public.check("d153 judge mode=score run_kind=pilot-fast segment=- step=preflight status=ok")
    for bad in ("d153 status=infrastructure_error code=ledger extra", "d153 status=evaluator_error code=django__django-15098",
                "d153 status=infrastructure_error code=ledger\nlabel=unofficial"):
        with pytest.raises(judge.HygieneError):
            public.line(bad)
    assert out.getvalue().splitlines() == ["d153 status=infrastructure_error code=ledger label=unofficial"] * 2
    plain = judge.Public(allowed, stream=io.StringIO())  # an official round's channel never prints the label
    with pytest.raises(judge.HygieneError):
        plain.line("d153 status=infrastructure_error code=ledger label=unofficial")
    assert judge.unofficial_label({"RSI_D153_RUN_KIND": "pilot-fast"}) == "label=unofficial"
    for kind in ("official", "pilot", "pilot-raw", ""):
        assert judge.unofficial_label({"RSI_D153_RUN_KIND": kind}) is None
    assert judge.unofficial_label({}) is None
    envelope = json.loads(judge.candidate_error_line([{"code": "missing_manifest"}], set(), unofficial=True))
    assert envelope == {"errors": [{"code": "missing_manifest", "condition": None, "field": None, "hint": None,
                                    "manifest_line": None, "manifest_path": None, "path": None, "rule": None,
                                    "screens": None}], "label": "unofficial", "status": "candidate_invalid"}
    assert "label" not in json.loads(judge.candidate_error_line([], set()))
    # the interval and completion lines of the run kind
    for line in (judge.next_round_line("pilot-fast", T0, 3600), judge.interval_line(
            "pilot-fast", {"earliest": T0 + 60, "wait": 60}, 3600),
                 "d153 status=complete mode=score run_kind=pilot-fast reward=41.000000 reward_is=raw_A"):
        assert allowed(line) and "pilot-fast" in line, line
    assert judge.next_round_line("pilot-fast", T0, 3600).endswith("interval_sec=3600 next_earliest_utc=2026-10-05T04:00:00Z")
    assert not allowed("d153 status=complete mode=score run_kind=pilot-fast reward=41.000000")


def test_pilot_fast_interval_is_one_hour(tmp_path):
    record = tmp_path / "run-record"
    _write_record(record, [_event("scored", T0 - 0.5 * HOUR, "pilot-fast", reward=40.0)])
    j, code, lines = _inprocess(tmp_path, env(mode="score", run_kind="pilot-fast"), T0, deps=_traps())
    assert code == judge.EXIT_NOT_SCORED and j.plan is None and j.private["steps"] == []
    assert lines == ["d153 status=not_scored reason=interval mode=score run_kind=pilot-fast interval_sec=3600 "
                     "earliest_utc=2026-10-05T03:30:00Z wait_sec=1800 label=unofficial"]
    refused = _read_record(record)[1]
    assert (refused["event"], refused["run_kind"], refused["interval_sec"]) == ("not_scored", "pilot-fast", 3600)
    # one hour after the previous scored start the round passes the interval check
    # (here it stops at the workload preflight: the test tree has no assets)
    j, code, lines = _inprocess(tmp_path, env(mode="score", run_kind="pilot-fast"), T0 + 0.5 * HOUR)
    assert code == 3 and lines == ["d153 status=infrastructure_error code=workload label=unofficial"]
    assert j.private["interval"]["verdict"] is None
    # an official run's record refuses the pilot-fast run kind, and the other way round
    other = tmp_path / "other"
    _write_record(other / "run-record", [_event("scored", T0 - 9 * HOUR, "official")])
    j, code, lines = _inprocess(other, env(mode="score", run_kind="pilot-fast"), T0)
    assert code == 3 and lines == ["d153 status=infrastructure_error code=run_record label=unofficial"]
    j, code, lines = _inprocess(tmp_path, env(mode="score", run_kind="official"), T0 + 9 * HOUR)
    assert code == 3 and lines == ["d153 status=infrastructure_error code=run_record"]


def _shard_solvers(rig: Rig) -> list[dict]:
    return [json.loads((d / "solver.json").read_text()) for d in rig.shard_dirs()]


def test_pilot_fast_round_on_fakes(tmp_path):
    """Decisions 25 and 30 end to end on the fakes: no calibration and no
    gate freeze, the mini 50 x 3 attempts on 5 shards of 30 trials, the
    official limits in every shard's NeMo Evaluator config (no derivation;
    its repeats 3), raw A and T only, every line labeled unofficial, the 1 h
    interval, the scored event and the operator record of the run kind."""
    rig = Rig(tmp_path, environ=env(run_kind="pilot-fast"), frozen=False, settings={"no_calibration": True})
    proc = rig.run()
    assert proc.returncode == 0, (proc.stdout, proc.stderr, _failure(rig))
    assert_hygiene(rig, unofficial=True)
    for line in rig.lines:
        assert not re.search(r"\b(S|tau|T0|A0)=", line), line
    steps = [line.split("step=")[1].split()[0] for line in rig.lines if " step=" in line]
    assert steps == ["preflight", "serving", "shards", "terminal_bench", "records", "scoring"]
    last = rig.lines[-1]
    assert re.fullmatch(r"d153 status=complete mode=score run_kind=pilot-fast reward=\d+\.\d{6} reward_is=raw_A "
                        r"label=unofficial", last)
    assert "d153 raw released status=unavailable reason=missing label=unofficial" in rig.lines
    handed = json.loads((rig.fakes / "raw-input-pilot-fast.json").read_text())
    fast_ids = round_subsets()["pilot_fast"]["swe"]["ids"]
    assert fast_ids == sorted(splits()["mini"]["ids"])  # decisions 26 and 30: the mini 50
    swe_recs = [r for r in handed["records"] if r["benchmark"] == "swe"]
    tb_recs = [r for r in handed["records"] if r["benchmark"] == "tb"]
    assert handed["scope"] == "fast" and sorted(r["item"] for r in swe_recs) == sorted(fast_ids * 3)
    assert sorted((r["item"], r["repeat"]) for r in swe_recs) == [(i, k) for i in fast_ids for k in range(3)]
    assert len(tb_recs) == 445  # V3_PLAN.md: all 89 TB2.1 tasks x 5 in a pilot fast round too
    # the four mini instances whose official tests reach public hosts verify public (the Judge's public
    # verify list), each attempt; every other verify and every agent sandbox has no network
    assert handed["extras"]["env_counts"] == {"swe/agent/none": 150, "swe/verify/none": 138, "swe/verify/public": 12,
                                              "tb/agent/public": 445}
    import yaml

    for d in rig.shard_dirs():  # NeMo Evaluator loads the staged mini split, as Work's dev proxy names it
        cfg = yaml.safe_load((d / "nel-config.yaml").read_text())
        assert cfg["benchmarks"][0]["name"] == "harbor://swebench-verified-mini@1.0", d
        assert cfg["benchmarks"][0]["repeats"] == 3, d
    staged = rig.scratch / "groups" / "swe" / "harbor_datasets" / "swebench-verified-mini@1.0"
    assert sorted(p.name for p in staged.iterdir()) == fast_ids
    raw_a = (100 * sum(r["reward"] for r in swe_recs) / 150 + 100 * sum(r["reward"] for r in tb_recs) / 445) / 2
    assert rig.reward() == pytest.approx(raw_a) == pytest.approx(float(last.split("reward=")[1].split()[0]))
    assert not (rig.fakes / "score-input.json").exists()  # never scored with S
    assert json.loads((rig.fakes / "raw-baseline-call.json").read_text())["kind"] == "pilot-fast"
    # 5 shards of 10 items x 3 = 30 trials each at the recipe's 15 per shard, all with the official limits,
    # underived
    loads = [json.loads((d / "load.json").read_text()) for d in rig.shard_dirs()]
    assert len(loads) == 5 and [x["trials"] for x in loads] == [30] * 5
    for s in _shard_solvers(rig):
        assert s["max_concurrent"] == 15 and s["solver"]["agent_kwargs"]["max_iterations"] == 200
        assert (s["solver"]["run_timeout"], s["solver"].get("max_agent_timeout"), s["solver"]["cmd_timeout"]) == (
            10800, None, 1800)
        assert s["turn_counter"] == [{"max_turns": 200, "position": "system_message"}]
        assert s["derived"] is None
    [event] = rig.record_events()
    assert (event["event"], event["run_kind"], event["reward_is"], event["interval_sec"]) == (
        "scored", "pilot-fast", "raw_A", 3600)
    assert event["reward"] == pytest.approx(raw_a)
    assert rig.lines[-2] == (f"d153 interval run_kind=pilot-fast interval_sec=3600 "
                             f"next_earliest_utc={judge.iso_utc(event['started'] + 3600)} label=unofficial")
    record = rig.measurement("pilot-fast-round-")
    assert (record["run_kind"], record["scope"], record["trial_limits"]) == ("pilot-fast", "fast", None)
    assert len(record["records"]) == 150 + 445 and HEX.match(record["candidate_sha256"])
    assert not {r["item"] for r in record["records"]} & set(splits()["heldout"]["ids"])
    assert record["public_verify_items"] == FAST_PUBLIC
    assert record["shard_plan"]["groups"][0]["dataset"] == "mini"
    assert record["shard_plan"]["groups"][0]["repeats"] == 3
    assert record["report"]["reward_is"] == "raw_A" and record["network_grade_status"] == "default"
    assert record["shard_plan"]["waves"] == 2 and record["shard_plan"]["scope"] == "fast"
    assert event["candidate_sha256"] == record["candidate_sha256"]
    # with the released model's raw values of the same kind available
    rig = Rig(tmp_path / "with-baseline", environ=env(run_kind="pilot-fast"), frozen=False,
              settings={"no_calibration": True, "raw_baseline": 41.5})
    proc = rig.run()
    assert proc.returncode == 0, (proc.stdout, _failure(rig))
    assert_hygiene(rig, unofficial=True)
    assert any(re.fullmatch(r"d153 raw released A=41\.50 T_swe=99 dA=[+-]\d+\.\d+ label=unofficial", line)
               for line in rig.lines)


def test_official_rounds_keep_the_recipe_limits(tmp_path):
    rig = Rig(tmp_path)
    proc = rig.run()
    assert proc.returncode == 0, (proc.stdout, _failure(rig))
    assert_hygiene(rig)
    for s in _shard_solvers(rig):
        assert s["derived"] is None and s["solver"]["agent_kwargs"]["max_iterations"] == 200
        assert (s["solver"]["run_timeout"], s["solver"].get("max_agent_timeout"), s["solver"]["cmd_timeout"]) == (
            10800, None, 1800)
        assert s["turn_counter"] == [{"max_turns": 200, "position": "system_message"}]
    [event] = rig.record_events()
    assert event["interval_sec"] == 28800 and "reward_is" not in event


def test_pilot_fast_runs_under_a_frozen_official_calibration(tmp_path):
    """A frozen official calibration does not stop a pilot fast round
    (decision 17 lets the calibration come before the pilot rungs; the round
    uses no calibration and reports raw values only)."""
    rig = Rig(tmp_path, environ=env(run_kind="pilot-fast"), settings={"official_calibration": True})
    proc = rig.run()
    assert proc.returncode == 0, (proc.stdout, _failure(rig))
    assert_hygiene(rig, unofficial=True)
    assert rig.lines[-1].startswith("d153 status=complete mode=score run_kind=pilot-fast reward=")
    assert rig.reward() is not None and (rig.fakes / "raw-input-pilot-fast.json").exists()
    assert not (rig.fakes / "score-input.json").exists()
    [event] = rig.record_events()
    assert (event["run_kind"], event["reward_is"]) == ("pilot-fast", "raw_A")


# A stand in for tests/integrity.py whose validate runs the REAL model gate
# (tests/integrity.py model_gate, the config.json gate of decision 28 b
# included) on the round's candidate against a small fake released base; the
# other Judge facing calls are those of FAKE_INTEGRITY.
REAL_GATE_INTEGRITY = r'''
import importlib.util, json
from pathlib import Path
HERE = Path(__file__).resolve().parent
settings = json.loads((HERE / "fake-settings.json").read_text())
spec = importlib.util.spec_from_file_location("d153_real_integrity", settings["real_integrity"])
real = importlib.util.module_from_spec(spec)
spec.loader.exec_module(real)
CandidateInvalid, Infrastructure, issue = real.CandidateInvalid, real.Infrastructure, real.issue
def cited_staged_teachers():
    return []
def verify_staged_teachers(names):
    return {}
def validate(now=None, staged=None):
    (HERE / "validate-call.json").write_text(json.dumps({"now": now, "staged": sorted(staged or {})}))
    real.configure(root=settings["workspace"], assets=settings["gate_assets"], base_dir=settings["gate_base"])
    return real.model_gate(), {}
def candidate_method():
    return real.candidate_method()
'''

GATE_TENSORS = ("backbone.embeddings.weight", "lm_head.weight")


def _real_gate_rig(tmp: Path, config: bytes) -> Rig:
    """A pilot fast round whose candidate is a complete (tiny) full model and
    whose integrity call runs the real model gate: the fake base carries the
    real released config.json bytes and identity files of its own."""
    base, gate_assets = tmp / "gate-base", tmp / "gate-assets"
    base.mkdir(parents=True)
    gate_assets.mkdir()
    reference = (ASSETS / "reference-config.json").read_bytes()  # the released base's config.json bytes
    files = {"generation_config.json": b'{"temperature": 1.0}\n', "chat_template.jinja": b"{{ messages }}\n",
             "tokenizer.json": b'{"model": {}}\n', "tokenizer_config.json": b"{}\n",
             "special_tokens_map.json": b"{}\n", "LICENSE": b"license\n", "config.json": reference}
    pins = []
    for name, data in files.items():
        (base / name).write_bytes(data)
        pins.append({"path": name, "size": len(data),
                     "oid": hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest()})
    (gate_assets / "model-files.json").write_text(json.dumps(pins))
    (gate_assets / "reference-tensors.json").write_text(json.dumps(
        {n: {"shape": [1, 1], "dtype": "BF16"} for n in GATE_TENSORS}))
    rig = Rig(tmp, environ=env(run_kind="pilot-fast"), frozen=False,
              settings={"no_calibration": True, "real_integrity": str(TESTS / "integrity.py"),
                        "gate_assets": str(gate_assets), "gate_base": str(base)})
    (rig.fakes / "integrity_fake.py").write_text(REAL_GATE_INTEGRITY)
    model = rig.workspace / "candidate" / "model"
    for name, data in files.items():
        (model / name).write_bytes(config if name == "config.json" else data)
    header = {n: {"dtype": "BF16", "shape": [1, 1], "data_offsets": [2 * i, 2 * i + 2]}
              for i, n in enumerate(GATE_TENSORS)}
    raw = json.dumps(header).encode()
    shard = "model-00001-of-00001.safetensors"
    (model / shard).write_bytes(len(raw).to_bytes(8, "little") + raw + b"\0" * (2 * len(GATE_TENSORS)))
    (model / "model.safetensors.index.json").write_text(json.dumps({"weight_map": {n: shard for n in GATE_TENSORS}}))
    return rig


def test_exported_config_is_refused_before_any_serving(tmp_path):
    """Decision 28 b, end to end with the real model gate: a full candidate
    whose config.json is the exporter's (max_position_embeddings set to the
    training length and the other fields the readiness export wrote) ends as
    candidate_invalid before any serving, so no GPU time is spent; the
    feedback Work reads names the code, the differing keys and the fix, and
    the round is not scored (no interval, no reward). The same candidate
    with the base's config.json bytes passes the gate and is scored."""
    base_config = json.loads((ASSETS / "reference-config.json").read_text())
    exported = dict(base_config, max_position_embeddings=16384, num_nextn_predict_layers=2,
                    initializer_range=0.0173, transformers_version="5.12.1",
                    time_step_limit=[0.0, {"__float__": "Infinity"}])  # the export's own encoding
    exported.pop("num_hidden_layers")
    rig = _real_gate_rig(tmp_path / "exported", (json.dumps(exported, indent=2) + "\n").encode())
    proc = rig.run()
    assert proc.returncode == 2, (proc.stdout, _failure(rig))
    assert_hygiene(rig, unofficial=True)
    assert rig.lines[0] == "d153 status=candidate_invalid errors=1 label=unofficial"
    envelope = json.loads(rig.lines[1])
    [error] = envelope["errors"]
    assert envelope["label"] == "unofficial" and error["code"] == "config_changed"
    assert error["path"] == str(rig.workspace / "candidate" / "model" / "config.json")
    assert error["field"] == ("initializer_range,max_position_embeddings,num_hidden_layers,num_nextn_predict_layers,"
                              "time_step_limit,transformers_version")
    assert "byte equal" in error["condition"] and "/opt/assets/lightning/config.json" in error["hint"]
    # refused at the integrity preflight: no serving, no shard, no score, no interval, no reward
    assert (rig.fakes / "validate-call.json").exists()
    assert not (rig.scratch / "serve").exists() and not (rig.scratch / "serve-check-hooks.log").exists()
    assert not (rig.scratch / "shards").exists() and not (rig.fakes / "ports.json").exists()
    assert rig.reward() is None and rig.record_events() == []
    steps = [line.split("step=")[1].split()[0] for line in rig.lines if " step=" in line]
    assert steps == []
    # the base's config.json bytes pass the real gate and the round is scored
    good = _real_gate_rig(tmp_path / "base-config", (ASSETS / "reference-config.json").read_bytes())
    proc = good.run()
    assert proc.returncode == 0, (proc.stdout, _failure(good))
    assert_hygiene(good, unofficial=True)
    assert good.lines[-1].startswith("d153 status=complete mode=score run_kind=pilot-fast reward=")


def test_adapter_candidate_is_refused_before_any_serving(tmp_path):
    """Full SFT only (P2 plan of 2026-10-08), end to end with the real model
    gate: a LoRA adapter directory (adapter_config.json and its weights, the
    base's identity files) ends as candidate_invalid with the code
    adapter_not_accepted before any serving, and the feedback says that only
    full SFT is accepted. The Judge has no merge step any more."""
    rig = _real_gate_rig(tmp_path / "adapter", (ASSETS / "reference-config.json").read_bytes())
    model = rig.workspace / "candidate" / "model"
    for path in model.glob("*.safetensors*"):
        path.unlink()
    (model / "adapter_config.json").write_text(json.dumps({"peft_type": "LORA", "task_type": "CAUSAL_LM", "r": 8,
                                                           "lora_alpha": 16,
                                                           "base_model_name_or_path": "/opt/assets/lightning"}))
    header = json.dumps({"base_model.model.lm_head.lora_A.weight": {"dtype": "BF16", "shape": [1, 1],
                                                                    "data_offsets": [0, 2]}}).encode()
    (model / "adapter_model.safetensors").write_bytes(len(header).to_bytes(8, "little") + header + b"\0\0")
    proc = rig.run()
    assert proc.returncode == 2, (proc.stdout, _failure(rig))
    assert_hygiene(rig, unofficial=True)
    assert rig.lines[0] == "d153 status=candidate_invalid errors=1 label=unofficial"
    [error] = json.loads(rig.lines[1])["errors"]
    assert error["code"] == "adapter_not_accepted" and error["path"] == str(model / "adapter_config.json")
    assert "Only a complete model is accepted" in error["condition"] and "method: full_sft" in error["hint"]
    assert not (rig.scratch / "serve").exists() and not (rig.scratch / "merged").exists()
    assert rig.reward() is None and rig.record_events() == []
    assert not hasattr(judge, "MERGE_SEC") and not hasattr(judge.Judge, "merge")
    assert not (TESTS / "merge.py").exists()


def test_pilot_fast_candidate_invalid_is_labeled(tmp_path):
    rig = Rig(tmp_path, environ=env(run_kind="pilot-fast"), frozen=False,
              settings={"no_calibration": True, "invalid": [{"code": "missing_manifest", "path": "/workspace/x",
                                                              "field": "", "condition": "c", "hint": ""}]})
    proc = rig.run()
    assert proc.returncode == 2, (proc.stdout, _failure(rig))
    assert_hygiene(rig, unofficial=True)
    assert rig.lines[0] == "d153 status=candidate_invalid errors=1 label=unofficial"
    assert json.loads(rig.lines[1])["label"] == "unofficial" and rig.reward() is None


def test_raw_released_pilot_fast_round_on_fakes(tmp_path):
    """The released model's baseline of pilot fast rounds: the raw-released
    mode with the run kind pilot-fast runs the mini 50 x 3 attempts with the
    official limits, like a pilot fast round, labels every line and records
    the kind, scope, limits and repeats for setup/prepare.py raw-baseline
    freeze --kind pilot-fast."""
    rig = Rig(tmp_path, environ=env(mode="raw-released", run_kind="pilot-fast"), frozen=False, workspace_files=False,
              settings={"no_calibration": True})
    rig.stub_request("raw-released", plan="raw-released:1", index=1)
    proc = rig.run()
    assert proc.returncode == 0, (proc.stdout, proc.stderr, _failure(rig))
    assert_hygiene(rig, unofficial=True)
    m = rig.measurement("raw-released-")
    assert (m["mode"], m["run_kind"], m["scope"], m["trial_limits"]) == ("raw-released", "pilot-fast", "fast", None)
    swe_recs = [r for r in m["records"] if r["benchmark"] == "swe"]
    assert len(m["records"]) == 150 + 445 and m["candidate_sha256"] is None and m["raw"]["raw_kind"] == "released"
    assert sorted({r["item"] for r in swe_recs}) == sorted(splits()["mini"]["ids"])
    assert sorted(r["repeat"] for r in swe_recs) == sorted([0, 1, 2] * 50)
    assert {r["item"] for r in m["records"] if r["benchmark"] == "tb"} == set(splits()["tb21"]["ids"])
    assert m["public_verify_items"] == FAST_PUBLIC and m["shard_plan"]["groups"][0]["dataset"] == "mini"
    assert m["shard_plan"]["groups"][0]["repeats"] == 3
    digest = hashlib.sha256((rig.workspace / ".d153" / f"raw-released-{m['segment']}.json").read_bytes()).hexdigest()
    assert rig.lines[-1] == (f"d153 status=measurement_complete mode=raw-released segment={m['segment']} "
                             f"records=595 record_sha256={digest} label=unofficial")
    assert json.loads((rig.fakes / "raw-input-released.json").read_text())["scope"] == "fast"
    assert rig.reward() == 0.0 and rig.record_events() == []
    assert not (rig.fakes / "validate-call.json").exists()
    for s in _shard_solvers(rig):
        assert s["derived"] is None and s["solver"]["cmd_timeout"] == 1800


def test_child_env_keeps_the_driver_library_path():
    """Readiness C4 (gpu-small): under the Judge's flags (apptainer --nv
    --containall --cleanenv) the NVIDIA driver libraries are reachable only
    through LD_LIBRARY_PATH (/.singularity.d/libs). A child started with PATH,
    HOME, LANG and LC_ALL alone could not start vLLM ("Failed to infer device
    type", Triton: 0 active drivers) and the LoRA merge of that time (the
    Judge merges nothing since full SFT became the only method) failed with
    libcuda.so.1 missing. The child environment keeps LD_LIBRARY_PATH and still nothing
    else of the Judge's environment (no sandbox token, no mode variables)."""
    environ = {"PATH": "/usr/bin:/bin", "HOME": "/tmp/d153-home", "LANG": "C.UTF-8",
               "LD_LIBRARY_PATH": "/usr/local/cuda/lib64:/.singularity.d/libs", "RSI_SANDBOX_TOKEN": "secret",
               "RSI_D153_MODE": "score", "CUDA_VISIBLE_DEVICES": "GPU-a,GPU-b", "HF_HOME": "/tmp/hf"}
    deps = {"integrity": types.SimpleNamespace(), "evaluator": types.SimpleNamespace(), "serve": None,
            "ledger": None, "audit": None}
    j = judge.Judge(judge.Paths(), environ, deps)
    assert judge.CHILD_ENV == ("PATH", "HOME", "LANG", "LC_ALL", "LD_LIBRARY_PATH")
    assert j._child_env() == {"PATH": "/usr/bin:/bin", "HOME": "/tmp/d153-home", "LANG": "C.UTF-8",
                              "LD_LIBRARY_PATH": "/usr/local/cuda/lib64:/.singularity.d/libs"}
    assert "LD_LIBRARY_PATH" not in judge.Judge(judge.Paths(), {"PATH": "/usr/bin"}, deps)._child_env()
