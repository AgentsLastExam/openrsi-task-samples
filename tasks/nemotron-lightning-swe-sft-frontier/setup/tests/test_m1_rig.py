"""Offline checks of the M1 rig (WP17): fixtures, stub, relay, policy, wording.

Run from the task root: ``python -m pytest setup/tests/test_m1_rig.py``.
Everything runs offline with the standard library and pytest. Opt in:

* ``D153_M1_FORBID``: comma separated site strings (cluster, host, account,
  path names) that must not occur in ``setup/m1`` or in any fixture.
* ``D153_M1_LIVE=1`` with the broker endpoint environment
  (``RSI_SANDBOX_SOCKET``, ``RSI_SANDBOX_TOKEN``, ``RSI_SANDBOX_PYTHONPATH``)
  of a running rig broker: the broker smoke (``smoke.py``) runs against it.
"""

from __future__ import annotations

import base64
import hashlib
import importlib
import json
import lzma
import os
import re
import subprocess
import sys
import tomllib
import urllib.error
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
M1 = ROOT / "setup" / "m1"
FIXTURES = M1 / "fixtures"
sys.path.insert(0, str(M1))

import recorder  # noqa: E402
import stub_model  # noqa: E402
import stub_scripts  # noqa: E402

TOOLS = [
    {"type": "function", "function": {"name": "terminal", "parameters": {
        "type": "object", "properties": {
            "command": {"type": "string"}, "is_input": {"type": "boolean"},
            "security_risk": {"type": "string", "enum": ["LOW", "MEDIUM", "HIGH"]}},
        "required": ["command", "security_risk"]}}},
    {"type": "function", "function": {"name": "file_editor", "parameters": {
        "type": "object", "properties": {
            "command": {"type": "string"}, "path": {"type": "string"},
            "view_range": {"anyOf": [{"type": "array", "items": {"type": "integer"}}, {"type": "null"}]}},
        "required": ["command", "path"]}}},
    {"type": "function", "function": {"name": "finish", "parameters": {
        "type": "object", "properties": {"message": {"type": "string"}}, "required": ["message"]}}},
]


def read_xz_jsonl(path: Path) -> list[dict]:
    return [json.loads(line) for line in lzma.decompress(path.read_bytes()).decode().splitlines() if line]


def post(url: str, body: dict, headers: dict | None = None):
    request = urllib.request.Request(url, data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, list(response.headers.items()), response.read()
    except urllib.error.HTTPError as error:
        return error.code, list(error.headers.items()), error.read()


@pytest.fixture
def stub(tmp_path):
    script = {"steps": [
        {"reasoning": "Look.", "content": "", "tools": [{"role": "bash", "args": {"command": "ls"}}]},
        {"reasoning": "View.", "content": "", "tools": [{"role": "editor", "args": {
            "command": "view", "path": "/x.py", "view_range": "[1, 2]"}}]},
        {"error": "context_length"},
        {"error": "internal"},
        {"text": "Thinking\n</think>\n\nplain"},
    ]}
    server, _ = stub_model.serve_in_thread(script=script, record=str(tmp_path / "stub.jsonl"), seed=3, model="served")
    yield server, tmp_path
    server.shutdown()


# The stub.
def test_stub_tool_call_response_has_the_vllm_shape(stub):
    server, tmp_path = stub
    url = f"http://127.0.0.1:{server.server_address[1]}/v1/chat/completions"
    status, headers, raw = post(url, {"model": "served", "messages": [{"role": "user", "content": "hi"}],
                                      "tools": TOOLS}, {"X-Request-Id": "abc.000001.deadbeef"})
    assert status == 200
    assert [k for k, _ in headers] == ["date", "server", "content-length", "content-type"]
    body = json.loads(raw)
    assert list(body) == ["id", "object", "created", "model", "choices", "service_tier", "system_fingerprint",
                          "usage", "prompt_logprobs", "prompt_token_ids", "prompt_text", "kv_transfer_params",
                          "ec_transfer_params", "metrics"]
    assert body["id"] == "chatcmpl-abc.000001.deadbeef" and body["model"] == "served"
    choice = body["choices"][0]
    assert list(choice) == ["index", "message", "logprobs", "finish_reason", "stop_reason", "token_ids",
                            "routed_experts"]
    assert choice["finish_reason"] == "tool_calls"
    message = choice["message"]
    assert list(message) == ["role", "content", "refusal", "annotations", "audio", "function_call",
                             "tool_calls", "reasoning"]
    assert message["content"] is None and message["reasoning"] == "Look."
    call = message["tool_calls"][0]
    assert re.fullmatch(r"chatcmpl-tool-[0-9a-f]{16}", call["id"])
    assert call["function"] == {"name": "terminal", "arguments": '{"command": "ls", "security_risk": "LOW"}'}
    assert raw == json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()


def test_stub_coerces_arguments_to_the_tool_schema(stub):
    server, _ = stub
    url = f"http://127.0.0.1:{server.server_address[1]}/v1/chat/completions"
    post(url, {"model": "served", "messages": [], "tools": TOOLS})
    _, _, raw = post(url, {"model": "served", "messages": [], "tools": TOOLS})
    call = json.loads(raw)["choices"][0]["message"]["tool_calls"][0]
    assert json.loads(call["function"]["arguments"]) == {"command": "view", "path": "/x.py", "view_range": [1, 2]}
    assert call["function"]["arguments"] == '{"command": "view", "path": "/x.py", "view_range": [1, 2]}'


def test_stub_context_length_error_is_the_vllm_body(stub):
    server, _ = stub
    url = f"http://127.0.0.1:{server.server_address[1]}/v1/chat/completions"
    for _ in range(2):
        post(url, {"model": "served", "messages": [], "tools": TOOLS})
    status, _, raw = post(url, {"model": "served", "messages": []})
    assert status == 400
    assert raw == (
        b'{"error":{"message":"This model\'s maximum context length is 262144 tokens. However, you requested 0 '
        b'output tokens and your prompt contains at least 262145 input tokens, for a total of at least 262145 '
        b'tokens. Please reduce the length of the input prompt or the number of requested output tokens. '
        b'(parameter=input_tokens, value=262145)","type":"BadRequestError","param":"input_tokens","code":400}}'
    )
    status, _, raw = post(url, {"model": "served", "messages": []})
    assert status == 500 and json.loads(raw)["error"]["type"] == "InternalServerError"
    status, _, raw = post(url, {"model": "served", "messages": []})
    body = json.loads(raw)
    assert body["choices"][0]["message"]["content"] == "\n\nplain"
    assert body["choices"][0]["message"]["reasoning"] == "Thinking"
    assert "tool_calls" not in body["choices"][0]["message"]


def test_stub_records_every_request_with_raw_bytes(stub):
    server, tmp_path = stub
    base = f"http://127.0.0.1:{server.server_address[1]}"
    sent = json.dumps({"model": "served", "messages": [{"role": "user", "content": "é"}], "tools": TOOLS},
                      ensure_ascii=False).encode()
    request = urllib.request.Request(base + "/v1/chat/completions", data=sent,
                                     headers={"Content-Type": "application/json", "X-Custom": "1"})
    urllib.request.urlopen(request, timeout=10).read()
    with urllib.request.urlopen(base + "/health", timeout=10) as response:
        assert response.status == 200 and response.read() == b""
    with pytest.raises(urllib.error.HTTPError) as missing:
        urllib.request.urlopen(base + "/nope", timeout=10)
    assert missing.value.code == 404
    rows = [json.loads(line) for line in (tmp_path / "stub.jsonl").read_text().splitlines()]
    assert [r["path"] for r in rows] == ["/v1/chat/completions", "/health", "/nope"]
    first = rows[0]
    assert base64.b64decode(first["body_b64"]) == sent
    assert first["body_sha256"] == hashlib.sha256(sent).hexdigest()
    assert ["X-Custom", "1"] in first["headers"] and first["method"] == "POST"
    assert first["response"]["status"] == 200 and first["note"]["call"] == 1


def test_parse_output_rules():
    assert stub_model.parse_output("only reasoning") == ("only reasoning", None, [])
    reasoning, content, calls = stub_model.parse_output(
        "r \n</think>\n\ntext <tool_call>\n<function=terminal>\n<parameter=command>\nls\n</parameter>\n</function>\n</tool_call>",
        TOOLS)
    assert (reasoning, content) == ("r", "text") and calls == [("terminal", '{"command": "ls"}')]
    assert stub_model.parse_output("x\n</think>\n\nplain ", None) == ("x", "\n\nplain ", [])


def test_stub_matches_vllm_golden_bodies():
    """Golden bodies produced by vLLM 0.26.0's own parser and protocol code
    on the rig (``vllm_fidelity.py``), tool call ids normalized."""
    report = json.loads((FIXTURES / "vllm-fidelity.json").read_text())
    assert report["vllm_version"] == "0.26.0"
    assert report["equal"] == report["cases"] and report["context_error_equal"]
    assert report["golden"]
    for case in report["golden"]:
        ours = stub_model.chat_completion(case["request"], case["text"], ids=stub_model.Ids(0), model="served",
                                          request_id="fixed", prompt_tokens=11, created=1)
        ours["usage"].update(completion_tokens=7, total_tokens=18)
        theirs = json.loads(case["vllm_body"])
        for body in (ours, theirs):
            for call in body["choices"][0]["message"].get("tool_calls", []):
                call["id"] = "X"
        assert stub_model.render_json(ours) == stub_model.render_json(theirs), case["text"]


def test_scripts_cover_the_chain_cases():
    oh = stub_scripts.openhands_script()
    assert len(oh["steps"]) > 200
    assert any(step.get("error") == "internal" for step in oh["steps"])
    assert not any(t.get("role") == "finish" for step in oh["steps"] for t in step.get("tools", ()))
    tb = stub_scripts.terminus_script()
    errors = [i for i, step in enumerate(tb["steps"]) if step.get("error") == "context_length"]
    assert len(errors) == 2 and errors[1] - errors[0] > 10
    body = json.loads(tb["steps"][0]["content"])
    assert set(body) == {"analysis", "plan", "commands", "task_complete"}


# The relay.
def test_relay_is_byte_transparent(stub, tmp_path):
    """What the client sends reaches the upstream unchanged (bytes, headers
    in order, minus hop by hop ones) and what the upstream answers reaches
    the client unchanged (status, headers in order, body bytes)."""
    server, _ = stub
    relay, _ = recorder.serve_in_thread(upstream=("127.0.0.1", server.server_address[1]),
                                        record=str(tmp_path / "client.jsonl"))
    try:
        url = f"http://127.0.0.1:{relay.server_address[1]}/v1/chat/completions"
        sent = json.dumps({"model": "served", "messages": [{"role": "user", "content": "é"}], "tools": TOOLS},
                          ensure_ascii=False).encode()
        request = urllib.request.Request(url, data=sent, headers={"Content-Type": "application/json",
                                                                  "X-Request-Id": "abc.000001.deadbeef"})
        with urllib.request.urlopen(request, timeout=10) as response:
            status, headers, raw = response.status, list(response.headers.items()), response.read()
        client = [json.loads(line) for line in (tmp_path / "client.jsonl").read_text().splitlines()]
        upstream = [json.loads(line) for line in (tmp_path / "stub.jsonl").read_text().splitlines()]
        assert len(client) == 1 and len(upstream) == 1
        assert base64.b64decode(client[0]["body_b64"]) == sent == base64.b64decode(upstream[0]["body_b64"])
        hop = {"connection", "keep-alive", "proxy-connection", "te", "trailers", "upgrade"}
        assert upstream[0]["headers"] == [h for h in client[0]["headers"] if h[0].lower() not in hop]
        assert (upstream[0]["method"], upstream[0]["path"]) == (client[0]["method"], client[0]["path"])
        assert status == 200 == upstream[0]["response"]["status"] == client[0]["response"]["status"]
        assert [list(h) for h in headers] == upstream[0]["response"]["headers"] == client[0]["response"]["headers"]
        assert [k for k, _ in headers] == ["date", "server", "content-length", "content-type"]
        assert raw == base64.b64decode(upstream[0]["response"]["body_b64"])
        assert raw == base64.b64decode(client[0]["response"]["body_b64"])
        assert json.loads(raw)["id"] == "chatcmpl-abc.000001.deadbeef"
    finally:
        relay.shutdown()


# Fixtures.
def fixture_files() -> dict[str, str]:
    lines = (FIXTURES / "SHA256SUMS").read_text().splitlines()
    return {name: digest for digest, name in (line.split("  ", 1) for line in lines)}


def test_fixture_sha256_sums_match():
    sums = fixture_files()
    assert {"openhands/client.jsonl.xz", "openhands/upstream.jsonl.xz", "terminus/client.jsonl.xz",
            "terminus/upstream.jsonl.xz", "derived/system_variants.jsonl.xz", "manifest.json"} <= set(sums)
    for name, digest in sums.items():
        assert hashlib.sha256((FIXTURES / name).read_bytes()).hexdigest() == digest, name


def test_fixture_records_are_complete_and_hashed():
    manifest = json.loads((FIXTURES / "manifest.json").read_text())
    for name in ("openhands/client", "openhands/upstream", "terminus/client", "terminus/upstream"):
        records = read_xz_jsonl(FIXTURES / f"{name}.jsonl.xz")
        assert len(records) == manifest["counts"][name]["records"]
        for record in records:
            body = base64.b64decode(record["body_b64"])
            assert hashlib.sha256(body).hexdigest() == record["body_sha256"]
            response = base64.b64decode(record["response"]["body_b64"])
            assert hashlib.sha256(response).hexdigest() == record["response"]["body_sha256"]
            assert record["method"] == "POST" and isinstance(record["headers"], list)


def session_turns(records):
    counts, out = {}, []
    for record in records:
        match = re.match(r"^/s/([0-9a-f]+)/", record["path"])
        sid = match.group(1) if match else None
        counts[sid] = counts.get(sid, 0) + 1
        out.append((counts[sid], record))
    return out


def test_openhands_fixture_reaches_the_turn_counter_cases():
    records = read_xz_jsonl(FIXTURES / "openhands" / "client.jsonl.xz")
    turns = dict(session_turns(records))
    for turn in (159, 160, 189, 190, 200, 201):
        assert turn in turns, turn
    assert turns[201]["response"]["status"] == 429
    assert b"session_budget_exhausted" in base64.b64decode(turns[201]["response"]["body_b64"])
    statuses = {r["response"]["status"] for r in records}
    assert 500 in statuses  # the stub's 500 passed through, then LiteLLM retried
    first = json.loads(base64.b64decode(records[0]["body_b64"]))
    assert first["tools"] and any(m["role"] == "system" for m in first["messages"])
    later = json.loads(base64.b64decode(records[5]["body_b64"]))
    assert any(m.get("tool_calls") for m in later["messages"] if m["role"] == "assistant")


def test_openhands_upstream_shows_the_reference_chain():
    records = read_xz_jsonl(FIXTURES / "openhands" / "upstream.jsonl.xz")
    first = json.loads(base64.b64decode(records[0]["body_b64"]))
    assert first["temperature"] == 1.0 and first["top_p"] == 0.95
    assert first["chat_template_kwargs"] == {"enable_thinking": True} and first["skip_special_tokens"] is False
    assert "max_tokens" not in first and "max_completion_tokens" not in first
    headers = {k.lower(): v for k, v in records[0]["headers"]}
    assert headers["authorization"].startswith("Bearer ")
    assert all(not r["path"].startswith("/s/") for r in records)


def test_terminus_fixture_has_both_context_errors_and_the_summarization():
    records = read_xz_jsonl(FIXTURES / "terminus" / "client.jsonl.xz")
    errors = [r for r in records if r["response"]["status"] == 400]
    assert len(errors) == 2
    for record in errors:
        body = json.loads(base64.b64decode(record["response"]["body_b64"]))
        assert body["error"]["param"] == "input_tokens"
    texts = [json.loads(base64.b64decode(r["body_b64"]))["messages"][-1]["content"] for r in records]
    as_text = [t if isinstance(t, str) else json.dumps(t) for t in texts]
    for prefix in (stub_model.Script.SUMMARY_PROMPT, stub_model.Script.QUESTIONS_PROMPT,
                   stub_model.Script.ANSWERS_PROMPT):
        assert any(t.startswith(prefix) for t in as_text), prefix
    manifest = json.loads((FIXTURES / "manifest.json").read_text())
    assert manifest["cases"]["replay_candidates"]["terminus"]["content_hash"]
    assert manifest["cases"]["replay_candidates"]["openhands"]["tool_id"]
    assert manifest["capture_bytes_per_episode"]


def test_derived_fixtures_are_labelled_synthetic():
    records = read_xz_jsonl(FIXTURES / "derived" / "system_variants.jsonl.xz")
    assert records and all(r["derived"] is True and r["transformation"] for r in records)
    kinds = set()
    for record in records:
        body = json.loads(base64.b64decode(record["body_b64"]))
        systems = [m for m in body["messages"] if m["role"] == "system"]
        kinds.add((len(systems), tuple(type(m["content"]).__name__ for m in systems)))
    assert any(n >= 2 for n, _ in kinds)
    assert any("list" in shapes for _, shapes in kinds) and any("str" in shapes for _, shapes in kinds)


# Policy, pins, job script, wording.
PLACEHOLDER_SITE = {"RSI_E2B_KEY_FILE": "/placeholder/key", "D153_M1_TEMPLATE_PREFIX": "rsi",
                    "D153_M1_E2B_MAX_HOURS": "1"}


def test_rig_policy_has_the_d153_shapes():
    import rig_policy

    policy = tomllib.loads(rig_policy.policy_toml(PLACEHOLDER_SITE))
    host = policy["environments"]["host"]
    assert host["backend"] == "e2b" and host["e2b"]["api_key_file"] == "/placeholder/key"
    assert (host["request_slots_active"], host["request_slots_queued"], host["waiters"]) == (64, 256, 512)
    for phase in ("work", "judge"):
        grant = policy["environments"][phase]
        assert (grant["cpus_per_container"], grant["memory_mb_per_container"]) == (4, 8192)
        assert grant["max_envs_live"] <= 4 and grant["max_jobs_running"] == 4
    assert policy["environments"]["work"]["network"] == ["none"]
    assert policy["environments"]["judge"]["network"] == ["none", "public"]
    task = tomllib.loads(rig_policy.TASK_SANDBOX_TOML)["metadata"]["rsi_harness"]["sandbox"]
    assert task["version"] == 2


def test_rig_grant_resolves_through_the_harness(tmp_path):
    src = ROOT.parent / "RSI-Harness" / "src"
    try:
        sys.path.insert(0, str(src))
        import rsi_harness.runtime.sandbox_policy  # noqa: F401
    except Exception as error:  # noqa: BLE001
        pytest.skip(f"the bundled harness is not importable here: {error}")
    import rig_policy

    _, _, grant = rig_policy.resolve(PLACEHOLDER_SITE, tmp_path / "policy.toml")
    assert grant.environments.judge.network == ("none", "public")
    assert grant.environments.host.e2b.api_key_file == "/placeholder/key"
    # the phase lifetime fits the account's maximum sandbox length (the bundled harness, since 4e59f4e, refuses a longer one)
    hours = int(PLACEHOLDER_SITE.get("D153_M1_E2B_MAX_HOURS") or 1)
    assert grant.environments.work.max_env_lifetime_sec == min(86340, hours * 3600)
    _, _, day = rig_policy.resolve(dict(PLACEHOLDER_SITE, D153_M1_E2B_MAX_HOURS="24"), tmp_path / "policy24.toml")
    assert day.environments.judge.max_env_lifetime_sec == 86340


def test_pins_are_digest_pinned():
    pins = json.loads((M1 / "pins.json").read_text())
    for image in pins["images"].values():
        assert re.fullmatch(r"docker\.io/[a-z0-9._/-]+@sha256:[0-9a-f]{64}", image["ref"])
    for key in ("harbor_wheel", "uv_host", "uv_task"):
        assert re.fullmatch(r"[0-9a-f]{64}", pins[key]["sha256"])
    assert re.fullmatch(r"[0-9a-f]{40}", pins["nel"]["commit"]) and re.fullmatch(r"[0-9a-f]{40}", pins["harness"]["commit"])
    assert pins["images"]["swe"]["split"] == "mini"


def test_rig_pins_agree_with_the_benchmark_pins():
    """The rig's two images are the benchmark's own pins (WP9), and the
    SWE-V instance is a mini one, so no held out text reaches the fixtures."""
    images, splits = ROOT / "tests" / "assets" / "images.json", ROOT / "tests" / "assets" / "splits.json"
    if not (images.exists() and splits.exists()):
        pytest.skip("the benchmark pins (WP9) are not in the tree")
    pins = json.loads((M1 / "pins.json").read_text())["images"]
    table = json.loads(images.read_text())
    for kind, key in (("swe", "instance"), ("tb", "task")):
        entry = table[pins[kind][key]]
        assert entry["kind"] == kind
        assert pins[kind]["ref"].split("@", 1)[1] == entry["index_digest"]
        assert pins[kind]["amd64_digest"] == entry["amd64_digest"]
        assert pins[kind]["tag"] == entry["source_tag"]
    datasets = json.loads(splits.read_text())["datasets"]
    assert pins["swe"]["instance"] in datasets["mini"]["ids"]
    assert pins["swe"]["instance"] not in datasets["heldout"]["ids"]
    assert pins["tb"]["task"] in datasets["tb21"]["ids"]


def test_scenarios_are_blocked_without_their_work_packages(monkeypatch, tmp_path):
    """A scenario whose work packages are missing reports blocked and runs
    no trial; it is never reported as passed."""
    import scenarios
    from common import Results

    monkeypatch.setattr(scenarios, "available", lambda wp: (False, list(scenarios.PLUGS[wp])))
    ran = []
    for name in ("A", "B", "C"):
        results = Results(None)
        assert scenarios.run_scenario(name, results, tmp_path, runner=lambda kinds, out: ran.append(kinds)) == 0
        assert [item["status"] for item in results.items if item.get("status")] == ["blocked"]
        assert not results.failed and not any(item["ok"] is True for item in results.items)
    assert ran == []


def test_scenario_plug_points_find_the_branch_modules():
    import scenarios

    for wp in scenarios.PLUGS:
        assert scenarios.available(wp) == (True, []), wp


MANIFEST = json.loads((FIXTURES / "manifest.json").read_text())
SID = "0123456789abcdef"


def _chain(scaffold):
    chain = list(MANIFEST["proxy_interceptors"][scaffold])
    chain.insert(chain.index("payload_modifier"), "d153_ledger_tag")
    return chain


def _trial(kind, *, sid=SID, requests=5, reward=1.0, outcome="none", relay=None, **extra):
    keys = [f"{sid}.{n:06d}.0000beef" for n in range(1, requests + 1)]
    trial = {
        "exit": 0, "kind": kind, "nel": {"exit": 0, "seconds": 40.0},
        "hooks": {"hooks": ["H1", "H2", "H3", "H4"], "nel_files": 205, "harbor_files": 235, "gym_files": 5},
        "observer": {"sandboxes": [{"phase": "agent", "sid": sid, "network": "none", "relay": True,
                                    "login_path": "/root/.local/bin:/opt/miniconda3/bin:/usr/bin"},
                                   {"phase": "verify", "sid": None, "network": "none"}],
                     "proxy_interceptors": _chain("openhands"), "shim_outputs": ["System python3 is >=3.12, no shim needed"],
                     "patch_outputs": [{"rc": 0, "out": "llm_timeout: patched"}]},
        "upstream": {"requests": requests, "statuses": {"200": requests}, "request_ids": keys, "dp_rank_headers": 0,
                     "responses_with_reasoning": requests, "body_sha256": [f"{n:064x}" for n in range(requests)],
                     "response_bytes": [900] * requests},
        "ledger": [{"sid": sid, "key": key, "t": 0} for key in keys],
        "results": [{"reward": reward, "scoring": {"test_exit_code": 0, "d153": {"session": sid}}}],
        "attempts": [{"session": sid, "outcome": outcome}],
        "sandbox_events": [
            {"event": "manager", "config": {"benchmark": "swe", "relay": True, "layers_dir": "/l", "mirror_dir": "/m"}},
            {"event": "layers", "phase": "agent", "plan": ["l_task_std", "l_agent"]},
            {"event": "relay", "phase": "agent", "hello": {"pid": 7}},
            {"event": "start", "phase": "agent", "seconds": 20.0},
            {"event": "stop", "phase": "agent", "relay": relay or {
                "calls": requests, "restarts": 0, "fault_kinds": {}, "census": {}}},
            {"event": "layers", "phase": "verify", "plan": ["l_task_std"]},
            {"event": "start", "phase": "verify", "seconds": 9.0}],
        "execs": {"install_check_rc": [0], "sdk_installs": 0, "order_verify": ["h4", "test_sh"], "staged": 0,
                  "argv_bytes_max": 9000, "capture_bytes_per_episode": []},
        "mirror_census": 12, "captured_diff_equals_gold": [True],
        "relay_paths": {"POST /s/<own>/chat/completions": requests},
        "log": {"crash_verify": ["agent crashed with workspace changes"], "timed_out": [], "flushed": []},
    }
    trial.update(extra)
    return trial


def good_trials():
    main = _trial("a-main", requests=5)
    main["upstream"]["statuses"] = {"200": 4, "400": 1}
    main["t5_bash"] = ["\x1b[?2004l/opt/miniconda3/envs/testbed/bin/python\nPython 3.6.13\nD153_T5_PATH=..."]
    main["t4"] = {"hook_in_run_agent": True, "sampler_samples": 900, "unexplained_hosts": [], "other_outbound_sockets": [],
                  "explained": {"raw.githubusercontent.com": "litellm"}, "run_agent": {"9": {"PATH": "/x"}}}
    info = '{"info": null, "mode": "bundled"}'
    main["observer"]["t7"] = {"model": "openai/m", "bundled": {"rc": 0, "stdout": info},
                              "remote": {"rc": 0, "stdout": info.replace("bundled", "remote")}}
    main["t8"] = {"method_check_rerendered_equals_live": True, "longest": {"argv_bytes": 40000, "would_stage": False}}
    t3 = _trial("a-t3", requests=200)
    t3["t3"] = {"equal": True, "within_run": {"equal": True}, "upstream": {}, "client": {}}
    t6 = _trial("a-t6", requests=2, outcome="solve_timeout")
    t6["log"] = {"timed_out": ["agent.run() timed out"], "flushed": ["timed-out agent flushed after SIGTERM"]}
    b = _trial("b", requests=29)
    b["observer"]["proxy_interceptors"] = _chain("terminus")
    b["observer"]["sandboxes"][0]["network"] = "public"
    b["observer"]["stream_probe"] = ["d153-probe-out\n", "d153-probe-err\n", 7]
    b["upstream"]["statuses"] = {"200": 27, "400": 2}
    b["stub_log"] = ["step-1", "summary", "questions", "answers", "after"]
    b["sandbox_events"] = [e for e in b["sandbox_events"] if not (e["event"] == "start" and e["phase"] == "verify")]
    b["execs"]["capture_bytes_per_episode"] = [46, 158, 1397]
    c = _trial("c", requests=7, relay={"calls": 7, "restarts": 1, "gaps": 1, "resends": 1, "option_a": 6, "option_b": 1,
                                       "fault_kinds": {"relayd_exit": 1}})
    # Recorded in answer order: call 5 (relayd killed, answered late) after 7.
    c["upstream"]["body_sha256"] = ["a", "b", "c", "d", "e", "f", "e"]
    c["upstream"]["seq"] = [1, 2, 3, 4, 6, 7, 5]
    c["upstream"]["response_bytes"] = [800, 800, 800, 123000, 800, 800, 800]
    c["hooks_fired"] = [{"hook": "gap", "call": 2, "ok": True}, {"hook": "kill_relayd", "call": 5, "ok": True,
                                                               "result": {"rc": 0, "killed": "[41]"}}]
    c["c_markers"] = {"before-gap": True, "after-gap": True, "after-oversized": True, "lost-answer": False}
    return {"a-main": main, "a-t3": t3, "a-t6": t6, "b": b, "c": c}


def _run(name, trials, tmp_path, monkeypatch):
    import scenarios
    from common import Results

    monkeypatch.setattr(scenarios, "available", lambda wp: (True, []))
    results = Results(None)
    scenarios.run_scenario(name, results, tmp_path,
                           runner=lambda kinds, out: {kind: trials[kind] for kind in kinds})
    return {item["check"]: item["ok"] for item in results.items}


@pytest.mark.parametrize("name", ["A", "B", "C"])
def test_scenario_checks_pass_on_a_complete_trial_set(name, tmp_path, monkeypatch):
    checks = _run(name, good_trials(), tmp_path, monkeypatch)
    failed = [check for check, ok in checks.items() if ok is False]
    assert not failed, failed
    import scenarios

    assert len(checks) >= len(scenarios.TRIALS[name]) + 4


MUTATIONS = [
    ("A", "a-main", lambda t: t["results"][0].update(reward=0.0), "offline verify"),
    ("A", "a-main", lambda t: t["execs"].update(order_verify=["test_sh", "h4"]), "offline verify"),
    ("A", "a-main", lambda t: t["execs"].update(install_check_rc=[1], sdk_installs=1), "install check"),
    ("A", "a-main", lambda t: t["observer"].update(proxy_interceptors=_chain("openhands")[:-1]), "recipe chain"),
    ("A", "a-main", lambda t: t["sandbox_events"][4]["relay"].update(restarts=1), "through relayd"),
    ("A", "a-main", lambda t: t["ledger"].pop(), ("through relayd", "H3 stamped")),
    ("A", "a-main", lambda t: t["upstream"].update(dp_rank_headers=1), ("through relayd", "H3 stamped")),
    ("A", "a-main", lambda t: t["observer"]["sandboxes"][0].update(network="public"), "through relayd"),
    ("A", "a-main", lambda t: t.update(relay_paths={"POST /s/<own>/chat/completions": 4, "POST /v1/x": 1}),
     ("through relayd", "T4")),
    ("A", "a-main", lambda t: t["sandbox_events"][4]["relay"].update(census={"GET /health 200": 1}),
     ("through relayd", "T4")),
    ("A", "a-main", lambda t: t.update(captured_diff_equals_gold=[False]), "diff captured"),
    ("A", "a-main", lambda t: t["results"][0]["scoring"].update(d153={"session": "ffff"}), "H3 stamped"),
    ("A", "a-main", lambda t: t["t4"].update(unexplained_hosts=["example.org"]), "T4"),
    ("A", "a-main", lambda t: t.update(t5_bash=["/usr/bin/python\n"]), "T5"),
    ("A", "a-main", lambda t: t["observer"]["t7"]["remote"].update(stdout='{"info": {"max_input_tokens": 8}}'), "T7"),
    ("A", "a-main", lambda t: t["execs"].update(staged=1), "T8"),
    ("A", "a-t3", lambda t: t["t3"].update(equal=False), "T3"),
    ("A", "a-t3", lambda t: t["t3"].update(within_run={"equal": False}), "T3"),
    ("A", "a-t6", lambda t: t["log"].update(flushed=[]), "T6"),
    ("A", "a-t6", lambda t: t["attempts"][0].update(outcome="none"), "T6"),
    ("B", "b", lambda t: t.update(stub_log=["step-1"]), "summarization"),
    ("B", "b", lambda t: t["observer"].update(stream_probe=["d153-probe-out\nd153-probe-err\n", "", 7]), "separate"),
    ("B", "b", lambda t: t["execs"].update(capture_bytes_per_episode=[]), "capture bytes"),
    ("C", "c", lambda t: t["sandbox_events"][4]["relay"].update(resends=0), "RESEND"),
    ("C", "c", lambda t: t["upstream"].update(body_sha256=list("abcdefg")), "retried"),
    ("C", "c", lambda t: t["upstream"].update(body_sha256=list("abccdfe")), ("RESEND", "retried")),
    ("C", "c", lambda t: t["sandbox_events"][4]["relay"].update(option_b=0), "option B"),
    ("C", "c", lambda t: t["results"][0].update(reward=0.0), "completes"),
]


@pytest.mark.parametrize("name,kind,mutate,needle", MUTATIONS)
def test_scenario_checks_catch_each_defect(name, kind, mutate, needle, tmp_path, monkeypatch):
    trials = good_trials()
    mutate(trials[kind])
    checks = _run(name, trials, tmp_path, monkeypatch)
    failed = [check for check, ok in checks.items() if ok is False]
    needles = needle if isinstance(needle, tuple) else (needle,)
    assert failed and all(any(n in check for n in needles) for check in failed), failed


def test_scenario_trial_that_did_not_run_fails(tmp_path, monkeypatch):
    trials = good_trials()
    trials["b"] = {"error": "no trial.json (exit 1)", "exit": 1}
    checks = _run("B", trials, tmp_path, monkeypatch)
    assert checks["B: trial b ran"] is False and sum(ok is False for ok in checks.values()) >= 5


# T3 comparison.


def _renamed(records, seed=5):
    import copy
    import random

    rng = random.Random(seed)
    tools, responses = {}, {}

    def rename(data: bytes) -> bytes:
        data = re.sub(rb"chatcmpl-tool-[0-9a-f]{16}", lambda m: tools.setdefault(
            m.group(0), b"chatcmpl-tool-%016x" % rng.getrandbits(64)), data)
        data = re.sub(rb"chatcmpl-(?!tool-)[0-9a-f]{16}", lambda m: responses.setdefault(
            m.group(0), b"chatcmpl-%s.%06d.%08x" % (SID.encode(), len(responses) + 1, rng.getrandbits(32))), data)
        return re.sub(rb'"created":[0-9]+', b'"created":7', data)

    out = []
    for record in records:
        copy_ = copy.deepcopy(record)
        copy_["body_b64"] = base64.b64encode(rename(base64.b64decode(record["body_b64"]))).decode()
        copy_["response"]["body_b64"] = base64.b64encode(rename(base64.b64decode(record["response"]["body_b64"]))).decode()
        out.append(copy_)
    return out


def test_t3_equal_after_renaming_opaque_ids_only():
    import t3

    upstream = t3.posts(read_xz_jsonl(FIXTURES / "openhands" / "upstream.jsonl.xz"))
    assert t3.compare(upstream, upstream, side="upstream")["equal"]
    relayed = _renamed(upstream)
    for record in relayed:
        record["headers"] = record["headers"] + [["X-Request-Id", "k"]]
    report = t3.compare(upstream, relayed, side="upstream")
    assert report["equal"] and report["compared"] == 200


def test_t3_catches_a_changed_byte_a_header_and_a_missing_exchange():
    import copy

    import t3

    upstream = t3.posts(read_xz_jsonl(FIXTURES / "openhands" / "upstream.jsonl.xz"))
    changed = copy.deepcopy(upstream)
    body = base64.b64decode(changed[9]["body_b64"])
    changed[9]["body_b64"] = base64.b64encode(body.replace(b"turn-", b"turm-", 1)).decode()
    report = t3.compare(upstream, changed, side="upstream")
    assert not report["equal"] and report["mismatches"][0]["index"] == 9
    header = copy.deepcopy(upstream)
    header[3]["headers"][1][1] = "br"
    assert not t3.compare(upstream, header, side="upstream")["equal"]
    assert not t3.compare(upstream, upstream[:-1], side="upstream")["equal"]


def test_t3_client_side_reads_the_relay_records():
    import t3

    client = read_xz_jsonl(FIXTURES / "openhands" / "client.jsonl.xz")
    rows = [{"method": r["method"], "target": r["path"].replace("9a8fb3a06bc44469", SID), "version": "HTTP/1.1",
             "headers": [f"{k}: {v}" for k, v in r["headers"]], "body_b64": r["body_b64"],
             "response": {"status": f"HTTP/1.1 {r['response']['status']} X", "headers": [],
                          "framed_headers": [f"{k}: {v}" for k, v in r["response"]["headers"]],
                          "body_b64": r["response"]["body_b64"]}} for r in client]
    report = t3.compare(client, t3.client_records_from_relay(rows), side="client")
    assert report["equal"] and report["paths_equal"] == len(client)


def test_t3_within_run_compares_every_byte_without_renaming():
    import copy

    import t3

    client = read_xz_jsonl(FIXTURES / "openhands" / "client.jsonl.xz")[:20]
    captured = [{"t": n, "method": r["method"], "url": "http://127.0.0.1:4000" + r["path"], "headers": r["headers"],
                 "body_b64": r["body_b64"], "response": {"status": r["response"]["status"],
                                                         "headers": r["response"]["headers"],
                                                         "body_b64": r["response"]["body_b64"]}}
                for n, r in enumerate(client)]
    relayed = [{"method": r["method"], "target": r["path"], "headers": [f"{k}: {v}" for k, v in r["headers"]],
                "body_b64": r["body_b64"], "response": {"status": f"HTTP/1.1 {r['response']['status']} X",
                                                        "framed_headers": [f"{k}: {v}" for k, v in
                                                                           r["response"]["headers"]],
                                                        "body_b64": r["response"]["body_b64"]}} for r in client]
    report = t3.within_run(captured, relayed)
    assert report["equal"] and report["compared"] == 20
    for mutate in (lambda rows: rows[4]["headers"].reverse(),
                   lambda rows: rows[5].update(body_b64=base64.b64encode(b"{}").decode()),
                   lambda rows: rows[6]["response"].update(status=500),
                   lambda rows: rows.pop()):
        rows = copy.deepcopy(captured)
        mutate(rows)
        assert not t3.within_run(rows, relayed)["equal"]
    assert not t3.within_run([], [])["equal"]


# Stub scripts of the scenarios.


def test_hooked_script_runs_hooks_and_delays(tmp_path):
    import scenario_scripts

    seen, slept = [], []
    script = scenario_scripts.HookedScript(
        scenario_scripts.scenario_c("ZGlmZg=="),
        hooks={"gap": lambda call: seen.append(("gap", call)) or "g", "kill_relayd": lambda call: 1 / 0},
        sleep=slept.append)
    server, _ = stub_model.serve_in_thread(script={"steps": []}, record=str(tmp_path / "s.jsonl"), model="served")
    server.script = script
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}/v1/chat/completions"
        sizes = []
        for _ in range(7):
            _, _, raw = post(url, {"model": "served", "messages": [], "tools": TOOLS})
            sizes.append(len(raw))
    finally:
        server.shutdown()
    assert seen == [("gap", 2)] and slept == [5.0]
    assert [(f["hook"], f["call"], f["ok"]) for f in script.fired] == [("gap", 2, True), ("kill_relayd", 5, False)]
    import zlib

    assert len(zlib.compress(b"x" * 0 + json.dumps({"r": scenario_scripts.oversized_reasoning()}).encode(), 9)) > 48_750
    assert max(sizes) > 100_000 and sizes.index(max(sizes)) == 3


def test_scenario_scripts_apply_the_patch_through_the_terminal():
    import scenario_scripts

    patch = base64.b64encode(b"diff --git a/x b/x\n").decode()
    for build in (scenario_scripts.scenario_a, scenario_scripts.scenario_a_t6, scenario_scripts.scenario_c):
        steps = build(patch)["steps"]
        commands = [t["args"].get("command", "") for s in steps for t in s.get("tools", ())]
        assert any(patch in c and "git apply" in c for c in commands), build.__name__
    a = scenario_scripts.scenario_a(patch)["steps"]
    assert a[-1] == {"error": "context_length"} and a[0]["tools"][0]["args"]["command"].startswith("command -v python")
    assert scenario_scripts.scenario_a_t6(patch)["steps"][-1]["delay"] > 300


# Trial helpers and rig data.


def test_rig_overrides_list_only_the_trial_task(tmp_path):
    trial = pytest.importorskip("trial")
    for dataset, task in (("mini", "django__django-12050"), ("tb21", "regex-log")):
        target = trial.rig_overrides(dataset, task, tmp_path / dataset)
        names = {e["name"]: [t["name"] for t in e["tasks"]] for f in target.glob("*.json")
                 for e in json.loads(f.read_text())}
        split = json.loads((ROOT / "tests" / "assets" / "splits.json").read_text())["datasets"][dataset]
        assert names[split["registry_name"]] == [task]
        staged = trial.stage_dataset(dataset, task, tmp_path / "ds")
        assert staged.name == task and sorted(p.name for p in staged.parent.iterdir()) == [task]
    with pytest.raises(SystemExit):
        trial.rig_overrides("mini", "astropy__astropy-12907", tmp_path / "bad")


def test_shard_environment_is_the_design_list_plus_the_rig_additions(tmp_path, monkeypatch):
    trial = pytest.importorskip("trial")
    monkeypatch.setenv("PATH", "/bin")
    monkeypatch.setenv("UNRELATED", "x")
    dirs = {"mirror_work": tmp_path / "mw"}
    env = trial.shard_environment(tmp_path, tmp_path / "ds", tmp_path / "cfg.json", tmp_path / "rec",
                                  tmp_path / "ledger", dirs, tmp_path / "ov")
    design = {"PATH", "HOME", "HARBOR_DATASETS_DIR", "HARBOR_REGISTRY", "HARBOR_REGISTRY_OVERRIDE_DIR",
              "HARBOR_TASK_OVERLAY_DIR", "D153_SANDBOX_CONFIG", "D153_LEDGER_LOG", "D153_RECORDS_DIR",
              "HF_HUB_OFFLINE", "RSI_SANDBOX_SOCKET", "RSI_SANDBOX_TOKEN", "RSI_SANDBOX_PYTHONPATH"}
    rig = {"D153_MIRROR_WORK", "HARBOR_TELEMETRY", "PYTHONDONTWRITEBYTECODE", "CUDA_VISIBLE_DEVICES"}
    assert set(env) <= design | rig and "UNRELATED" not in env and env["HF_HUB_OFFLINE"] == "1"
    swe = trial.backend_config("swe", tmp_path / "rec", {"layers": tmp_path / "l", "mirror": tmp_path / "m"})
    assert (swe["agent_network"], swe["verify_network_default"], swe["relay"]) == ("none", "none", True)
    tb = trial.backend_config("tb", tmp_path / "rec", {})
    assert (tb["agent_network"], tb["relay"]) == ("public", False)
    try:
        backend = importlib.import_module("d153nel.backend")
    except Exception:  # noqa: BLE001 (NeMo Evaluator not installed here)
        return
    for config in (swe, tb):
        assert backend.BackendConfig.from_dict(config).mode == "smoke"


def test_captured_diff_compares_by_change_not_by_hunk_context():
    trial = pytest.importorskip("trial")
    gold = ("diff --git a/q.py b/q.py\n--- a/q.py\n+++ b/q.py\n@@ -10,3 +10,3 @@ def resolve(self):\n"
            " a\n-b\n+c\n")
    git = gold.replace("@@ def resolve(self):", "@@ class Query(Base):").replace(
        "--- a/q.py", "index 1111111..2222222 100644\n--- a/q.py").rstrip("\n")
    assert trial.diff_body(git) == trial.diff_body(gold)
    assert trial.diff_body(git.replace("+c", "+d")) != trial.diff_body(gold)
    assert trial.diff_body(git.replace("@@ -10,3", "@@ -11,3")) != trial.diff_body(gold)


def test_census_summary_explains_every_outbound_attempt(tmp_path):
    trial = pytest.importorskip("trial")
    census = tmp_path / "census"
    census.mkdir()
    (census / "sampler.json").write_text(json.dumps({"samples": 50, "stopped": True, "remote": {
        "udp 10.0.0.2:4000 -> 8.8.8.8:53": {"states": ["ESTABLISHED"], "inbound": False, "remote_port": 53},
        "tcp 10.0.0.2:49983 -> 10.1.1.1:5555": {"states": ["ESTABLISHED"], "inbound": True, "remote_port": 5555},
        "tcp 10.0.0.2:51284 -> 192.0.2.1:80": {"states": ["TIME_WAIT"], "inbound": False, "remote_port": 80}},
        "run_agent": {"12": {"argv0": "/opt/openhands-sdk-venv/bin/python",
                             "environ": ["PATH=/root/.local/bin:/usr/bin", "LLM_MODEL=openai/m"]}}}))
    rows = [{"event": "start", "cmdline": "/opt/openhands-sdk-venv/bin/python /installed-agent/run_agent.py"},
            {"event": "socket.getaddrinfo", "args": ["'raw.githubusercontent.com'", "443"]},
            {"event": "socket.connect", "args": ["('127.0.0.1', 4000)"]}]
    (census / "py-12.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    summary = trial.census_summary(census)
    assert summary["hook_in_run_agent"] and summary["hosts"] == ["raw.githubusercontent.com"]
    assert not summary["unexplained_hosts"] and not summary["other_outbound_sockets"]
    assert len(summary["dns_sockets"]) == 1 and len(summary["inbound_sockets"]) == 1
    assert len(summary["platform_sockets"]) == 1 and "192.0.2.1" in summary["platform_explained"]
    assert summary["run_agent"]["12"]["LLM_MODEL"] == "openai/m"
    (census / "py-13.jsonl").write_text(json.dumps({"event": "socket.connect", "args": ["('93.184.216.34', 80)"]}) + "\n")
    assert trial.census_summary(census)["unexplained_hosts"] == ["93.184.216.34"]
    sampler = json.loads((census / "sampler.json").read_text())
    sampler["remote"]["tcp 10.0.0.2:40000 -> 93.184.216.34:443"] = {"states": ["SYN_SENT"], "inbound": False,
                                                                   "remote_port": 443}
    (census / "sampler.json").write_text(json.dumps(sampler))
    assert len(trial.census_summary(census)["other_outbound_sockets"]) == 1


def test_rigdata_links_only_artifacts_equal_to_the_committed_documents(tmp_path):
    import rigdata

    source = tmp_path / "src"
    (source / "uv").mkdir(parents=True)
    (source / "uv" / "a.tar.gz").write_bytes(b"artifact")
    digest = hashlib.sha256(b"artifact").hexdigest()
    doc = {"layers": [{"id": "l", "artifacts": [{"name": "uv/a.tar.gz", "sha256": digest, "size": 8}]}]}
    layers_json = tmp_path / "layers.json"
    layers_json.write_text(json.dumps(doc))
    report = rigdata.prepare_layers(source, tmp_path / "dest", layers_json)
    assert (tmp_path / "dest" / "uv" / "a.tar.gz").read_bytes() == b"artifact"
    assert (tmp_path / "dest" / "layers.json").read_bytes() == layers_json.read_bytes()
    assert report["artifacts"] == {"uv/a.tar.gz": digest}
    (source / "uv" / "a.tar.gz").write_bytes(b"artifacT")
    with pytest.raises(rigdata.RigDataError):
        rigdata.prepare_layers(source, tmp_path / "dest2", layers_json)
    mirror = tmp_path / "mirror"
    (mirror / "files").mkdir(parents=True)
    (mirror / "ghraw").mkdir()
    (mirror / "files" / "w.whl").write_bytes(b"w")
    lock = tmp_path / "verify-mirror.lock"
    lock.write_text("{}")
    report = rigdata.prepare_mirror(mirror, tmp_path / "m2", lock)
    assert report["parts"] == {"files": 1, "ghraw": 0} and (tmp_path / "m2" / "files" / "w.whl").exists()
    real = json.loads((ROOT / "environment" / "runtime" / "layers.json").read_text())
    assert len(rigdata.layer_artifacts(real)) >= 4


# nel_run plug points (I1, I5).


def test_nel_run_hook_plug_point_passes_the_pins_path(monkeypatch, tmp_path):
    import types

    import nel_run

    calls = []
    module = types.ModuleType("fakehooks")
    module.__file__ = str(tmp_path / "fakehooks.py")
    module.install = lambda pins: calls.append(pins) or {"hooks": ["H1", "H2", "H3", "H4"], "pins_sha256": "x"}
    monkeypatch.setitem(sys.modules, "fakehooks", module)
    monkeypatch.setenv("D153_M1_HOOKS", "fakehooks:install")
    monkeypatch.delenv("D153_M1_HOOKS_PINS", raising=False)
    report = nel_run.install_hooks(tmp_path)
    assert calls == [str(tmp_path / "nel-pins.json")] and report["installed"] == ["H1", "H2", "H3", "H4"]
    monkeypatch.setenv("D153_M1_HOOKS_PINS", "/p/pins.json")
    nel_run.install_hooks(tmp_path)
    assert calls[-1] == "/p/pins.json"


def test_nel_run_backend_plug_point_constructs_interface_i1(monkeypatch, tmp_path):
    import types

    import nel_run

    made = []

    class Config:
        @classmethod
        def from_dict(cls, data):
            made.append(("config", data))
            return ("cfg", data["benchmark"], data["mode"])

    class Manager:
        def __init__(self, *args, **kwargs):
            made.append(("manager", args, kwargs))

    module = types.ModuleType("fake.d153nel.backend")
    module.BackendConfig, module.RsiSandboxManager = Config, Manager
    Manager.__module__ = "fake.d153nel.backend"
    monkeypatch.setitem(sys.modules, "fake.d153nel.backend", module)
    monkeypatch.setenv("D153_M1_BACKEND", "fake.d153nel.backend:RsiSandboxManager")
    monkeypatch.setenv("D153_M1_WORKDIR", str(tmp_path))
    nel_run.make_manager(2, tmp_path, benchmark="swe", mode="gate-swe", verify_network="none")
    kind, args, kwargs = made[-1]
    assert kind == "manager" and args == (2, ("cfg", "swe", "gate-swe")) and kwargs == {}
    data = made[-2][1]
    assert data["mirror_dir"].endswith("mirror") and data["relay"] is False and data["agent_network"] == "none"
    nel_run.make_manager(2, tmp_path, benchmark="swe", mode="gate-swe-online")
    assert "mirror_dir" not in made[-2][1]
    nel_run.make_manager(1, tmp_path, benchmark="tb")
    assert made[-2][1]["agent_network"] == "public" and made[-1][1] == (1, ("cfg", "tb", "smoke"))
    out = tmp_path / "rec"
    out.mkdir()
    assert nel_run.cmd_record_oh(out) == 2
    assert "refuses by design" in json.loads((out / "record-oh.json").read_text())["reason"]


def test_gold_patch_comes_from_the_task_config(tmp_path):
    import nel_run

    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "config.json").write_text(json.dumps({"patch": "diff --git a/x b/x\n\n"}))
    assert nel_run.gold_patch(tmp_path) == "diff --git a/x b/x\n\n"


def test_job_script_renders_from_site_values(monkeypatch):
    import submit

    site = {"D153_M1_WORKDIR": "/work", "D153_M1_ACCOUNT": "acct", "D153_M1_PARTITION": "part",
            "D153_M1_GRES": "", "D153_M1_CPUS": "2", "D153_M1_MEM": "32G", "D153_M1_TIME": "2:00:00"}
    text = submit.script(site, "--steps smoke")
    assert "#SBATCH -A acct" in text and "#SBATCH -p part" in text and "--gres" not in text
    assert "export CUDA_VISIBLE_DEVICES=" in text and "job.py --steps smoke" in text
    site["D153_M1_GRES"] = "gpu:slice:1"
    assert "#SBATCH --gres=gpu:slice:1" in submit.script(site, "")


def rig_text_files():
    for path in sorted(M1.rglob("*")):
        if path.is_file() and path.suffix in (".py", ".md", ".example", ".json", "") and "fixtures" not in path.parts:
            if path.name in ("site.env",):
                continue
            yield path


def prose_lines(path: Path):
    """Comments and string literals of a Python file, every line otherwise."""
    if path.suffix != ".py":
        yield from path.read_text().splitlines()
        return
    import tokenize

    kinds = {tokenize.COMMENT, tokenize.STRING, getattr(tokenize, "FSTRING_MIDDLE", tokenize.STRING)}
    with open(path, "rb") as stream:
        for token in tokenize.tokenize(stream.readline):
            if token.type in kinds:
                yield from token.string.splitlines()


def test_rig_text_has_no_dash_punctuation():
    dashes = "".join(chr(c) for c in (0x2012, 0x2013, 0x2014, 0x2015))
    for path in list(rig_text_files()) + [FIXTURES / "README.md", Path(__file__)]:
        text = path.read_text()
        assert not any(c in text for c in dashes), path.name
        for line in prose_lines(path):
            # A hyphen or double hyphen between spaced words reads as a dash.
            assert not re.search(r"\w\s+-{1,2}\s+\w", line), (path.name, line)


def test_site_values_stay_out_of_the_repo():
    assert not (M1 / "site.env").exists() or "site.env" in (M1 / ".gitignore").read_text()
    words = [w for w in os.environ.get("D153_M1_FORBID", "").split(",") if w]
    if not words:
        pytest.skip("set D153_M1_FORBID to the site strings to check")
    for path in rig_text_files():
        text = path.read_text()
        for word in words:
            assert word not in text, path.name
    for path in FIXTURES.rglob("*.xz"):
        text = lzma.decompress(path.read_bytes()).decode("utf-8", "replace")
        decoded = [text]
        for line in text.splitlines():
            record = json.loads(line)
            decoded.append(base64.b64decode(record["body_b64"]).decode("utf-8", "replace"))
            if "response" in record:
                decoded.append(base64.b64decode(record["response"]["body_b64"]).decode("utf-8", "replace"))
        for word in words:
            assert not any(word in blob for blob in decoded), path.name


# Live (opt in).
@pytest.mark.skipif(os.environ.get("D153_M1_LIVE") != "1" or not os.environ.get("RSI_SANDBOX_SOCKET"),
                    reason="set D153_M1_LIVE=1 and the rig broker endpoint environment")
def test_live_broker_smoke(tmp_path):
    result = subprocess.run([sys.executable, str(M1 / "smoke.py"), "--out", str(tmp_path)],
                            capture_output=True, text=True, timeout=3600,
                            env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1"))
    report = json.loads((tmp_path / "smoke.json").read_text())
    failed = [c["check"] for c in report["checks"] if c["ok"] is False]
    assert result.returncode == 0 and not failed, failed
