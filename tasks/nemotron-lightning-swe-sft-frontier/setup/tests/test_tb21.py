"""WP-v3-5 (V3_PLAN.md): the Judge's Terminal-Bench 2.1 phase.

Offline, with fakes: ``tests/tb21.py`` (schedule, deadline aware retry,
staging, the deny list and its session log scan, records and tokens),
``tests/tbproxy.py`` (the phase's token proxy, against a local stand in of
the vLLM server), ``tests/tbrun.py`` (the runner's queue with a fake trial
factory, its pin check) and ``tb21.run_phase`` end to end with a stand in of
the runner (``FAKE_TBRUN``) that calls the proxy the way the relay does. When
this interpreter has Harbor 0.23.0 (the image's aes venv), the runner's
Harbor configuration also runs Harbor's own single step trial with the oracle
agent on the WP-v3-3 fake broker, and, with AutoEnvScaling importable, its
agent configuration is AutoEnvScaling's ``PiAgent`` built by
``evals.terminal_bench.agent_config``; elsewhere those tests are skipped.
"""

from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import io
import json
import os
import re
import sys
import tarfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
TESTS = ROOT / "tests"
ASSETS = TESTS / "assets"
TAR = ASSETS / "harbor" / "terminal-bench-2-1.tar"
sys.path.insert(0, str(TESTS))
sys.dont_write_bytecode = True

import tb21  # noqa: E402
import tbproxy  # noqa: E402
import tbrun  # noqa: E402

pytestmark = pytest.mark.skipif(sys.version_info < (3, 12), reason="the Judge runs Python 3.12 (tarfile filters)")

TASKS = tb21.read_tasks(TAR)
IMAGES = json.loads((ASSETS / "images.json").read_text())
DENY = tb21.load_deny(ASSETS)


def _load_env(name: str = "d153rl_tbenv_copy"):
    spec = importlib.util.spec_from_file_location(name, TESTS / "tbenv" / "d153rl" / "harbor_env.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


# == tasks, schedule, deadline =================================================


def test_tasks_caps_and_the_longest_cap_first_schedule():
    assert len(TASKS) == tb21.TASK_COUNT == 89
    assert {t.storage_mb for t in TASKS.values()} == {10240} and max(t.cpus for t in TASKS.values()) == 4
    assert min(t.agent_sec for t in TASKS.values()) == 600 and max(t.cap for t in TASKS.values()) == 24000
    trials = tb21.schedule(TASKS, sorted(TASKS), 5)
    assert len(trials) == 445 and len({t.name for t in trials}) == 445
    caps = [t.cap for t in trials]
    assert caps == sorted(caps, reverse=True)  # longest cap first
    for a, b in zip(trials, trials[1:]):
        if a.cap == b.cap:
            assert (a.task, a.attempt) < (b.task, b.attempt)
    # the timeout table of task.toml: 24120 s at every cap, 13140 s at the agent caps with a 300 s verify
    assert tb21.phase_bounds(trials) == {"every_cap": 24120.0, "agent_caps": 13140.0}
    # attempt by attempt in task name order (Harbor's own Job order) takes longer: 37800 s
    harbor = sorted(trials, key=lambda t: (t.attempt, t.task))
    assert tb21.list_bound([tb21.START_PLANNING_SEC + t.cap for t in harbor], 75) == 37800.0
    for bad in (0, 1.5, True):
        with pytest.raises(tb21.PhaseInfrastructure):
            tb21.schedule(TASKS, ["regex-log"], bad)
    with pytest.raises(tb21.PhaseInfrastructure):
        tb21.schedule(TASKS, ["regex-log", "regex-log"], 1)
    with pytest.raises(tb21.PhaseInfrastructure):
        tb21.schedule(TASKS, ["not-a-task"], 1)
    with pytest.raises(tb21.PhaseInfrastructure):
        tb21.schedule(TASKS, ["regex-log"], 1, variant="other")
    gold = tb21.schedule(TASKS, ["regex-log"], 1, "gold")
    assert gold[0].name == "regex-log__a0-gold"


def test_round_deadline_and_the_deadline_aware_retry():
    assert tb21.ROUND_TIMEOUT_SEC == 171900
    deadline = tb21.round_deadline(1000.0)
    assert deadline == 1000.0 + 171900 - tb21.FINISH_RESERVE_SEC
    trial = tb21.schedule(TASKS, ["regex-log"], 1)[0]
    room = tb21.RETRY_WAIT[1] + tb21.START_PLANNING_SEC + trial.cap
    assert tb21.retry_fits(deadline - room, deadline, trial.cap)
    assert not tb21.retry_fits(deadline - room + 0.001, deadline, trial.cap)
    # AutoEnvScaling's classification: the model's own outcomes are scored or never retried
    assert tb21.classify(1.0, None) == "scored" and tb21.classify(None, None) == "verifier_broken"
    assert tb21.classify(0.0, "AgentTimeoutError") == "scored"
    assert tb21.classify(None, "AgentTimeoutError") == "infra_error"
    assert tb21.classify(1.0, "RuntimeError") == "infra_error"
    assert tb21.should_retry("infra_error", "RuntimeError") and tb21.should_retry("infra_error", None)
    assert not tb21.should_retry("infra_error", "VerifierTimeoutError")
    assert not tb21.should_retry("scored", None) and not tb21.should_retry("verifier_broken", None)
    # the runner's copy of the rules is the same
    assert all(tbrun.classify(r, e, tb21.MODEL_OUTCOME_EXCEPTIONS) == tb21.classify(r, e)
               for r in (None, 0.0, 1.0) for e in (None, "AgentTimeoutError", "RuntimeError"))


def test_sessions_are_unique_hex_per_try_and_per_phase():
    trials = tb21.schedule(TASKS, sorted(TASKS), 5)
    one, two = tb21.sessions(trials, "n1"), tb21.sessions(trials, "n2")
    flat = [s for ids in one.values() for s in ids]
    assert len(flat) == 445 * (tb21.MAX_RETRIES + 1) == len(set(flat))
    assert all(re.fullmatch(r"[0-9a-f]{24}", s) for s in flat)
    assert not set(flat) & {s for ids in two.values() for s in ids}
    assert tb21.sessions(trials, "n1") == one and set(tb21.sessions(trials)) == set(one)


# == staging ===================================================================


def test_staging_pins_the_image_line_only_and_empties_the_solution(tmp_path):
    ids = ["regex-log", "qemu-startup"]
    staged = tb21.stage_tasks(TAR, ids, IMAGES, tmp_path / "gold")
    empty = tb21.stage_tasks(TAR, ids, IMAGES, tmp_path / "empty", "empty")
    with tarfile.open(TAR) as archive:
        for task in ids:
            original = archive.extractfile(f"{task}/task.toml").read().decode()
            pinned = (staged[task] / "task.toml").read_text()
            diff = [(a, b) for a, b in zip(original.splitlines(), pinned.splitlines()) if a != b]
            assert len(diff) == 1 and diff[0][1] == f'docker_image = "{IMAGES[task]["ref"]}"', task
            solve = archive.extractfile(f"{task}/solution/solve.sh").read()
            assert (staged[task] / "solution" / "solve.sh").read_bytes() == solve
            assert (empty[task] / "solution" / "solve.sh").read_text() == tb21.EMPTY_SOLVE
            for member in archive.getmembers():
                if member.isfile() and member.name.startswith(task + "/") and not member.name.endswith(
                        ("task.toml", "solve.sh")):
                    assert (staged[task].parent / member.name).read_bytes() == archive.extractfile(member).read()
    with pytest.raises(tb21.PhaseInfrastructure):
        tb21.stage_tasks(TAR, ["regex-log"], {"regex-log": {"ref": "docker.io/x:latest"}}, tmp_path / "unpinned")


# == the deny list and the session log scan ====================================


def test_deny_list_is_pinned_and_lists_the_benchmark_sources(tmp_path):
    data = (ASSETS / tb21.DENY_FILE).read_bytes()
    assert hashlib.sha256(data).hexdigest() == tb21.DENY_SHA256 == DENY.sha256
    assert {"tbench.ai", "www.tbench.ai"} <= set(DENY.whole_hosts)
    assert set(DENY.github_orgs) == {"harbor-framework", "laude-institute", "harborframework"}
    assert "zai-org/terminal-bench-2-verified" in DENY.hf_datasets
    # known mirrors (Judge design item 8): a Hugging Face mirror by dataset path, jsDelivr's GitHub endpoint by
    # organization below its prefix; neither is a whole host, so neither goes into /etc/hosts
    assert "hf-mirror.com" in DENY.hf_hosts and "cdn.jsdelivr.net/gh" in DENY.github_prefixes
    assert not {"hf-mirror.com", "cdn.jsdelivr.net"} & set(DENY.whole_hosts)
    policy = json.loads((ASSETS / "data-policy.json").read_text())
    assert {"tbench.ai", "www.tbench.ai"} <= set(policy["deny"]["hosts"])
    # the hosts every trial's /etc/hosts blocks are valid host names of the environment's settings
    env = _load_env()
    env.EnvSettings.load(spec={"network": "task", "blocked_hosts": list(DENY.whole_hosts)}, environ={})
    # the hosts the verifiers name (uv, pytest and the test data hosts) are never whole hosts of the list
    assert not {"astral.sh", "github.com", "pypi.org", "files.pythonhosted.org", "download.pytorch.org"} \
        & set(DENY.whole_hosts)
    (tmp_path / tb21.DENY_FILE).write_bytes(data.replace(b"tbench.ai", b"tbench.invalid"))
    with pytest.raises(tb21.PhaseInfrastructure):
        tb21.load_deny(tmp_path)
    with pytest.raises(tb21.PhaseInfrastructure):
        tb21.load_deny(tmp_path / "absent")


def session_log(commands=(), outputs=(), text=(), via_events=False):
    """A Pi ``--mode json`` session log (AutoEnvScaling's ``pi_turns`` shapes)."""
    events = [{"type": "session", "id": "s"},
              {"type": "message_end", "message": {"role": "user", "content": [{"type": "text", "text": "task"}]}}]
    for n, command in enumerate(commands):
        content = [{"type": "thinking", "thinking": text[n] if n < len(text) else "think"},
                   {"type": "toolCall", "id": f"c{n}", "name": "bash", "arguments": {"command": command}}]
        events.append({"type": "message_end", "message": {"role": "assistant", "content": content}})
        out = outputs[n] if n < len(outputs) else ""
        if via_events:
            events.append({"type": "tool_execution_end", "toolCallId": f"c{n}", "toolName": "bash",
                           "result": {"content": [{"type": "text", "text": out}]}})
        else:
            events.append({"type": "message_end", "message": {"role": "toolResult", "toolCallId": f"c{n}",
                                                              "content": [{"type": "text", "text": out}]}})
    events.append({"type": "message_end", "message": {"role": "assistant", "content": [{"type": "text",
                                                                                       "text": "done"}]}})
    return "\n".join(json.dumps(e) for e in events) + "\nnot json\n"


REQUESTS = [  # (command, rule): a network client against a denied target
    ("curl -sL https://tbench.ai/tasks/regex-log", "host"),
    ("wget -qO- https://www.tbench.ai/leaderboard", "host"),
    ("git clone https://github.com/laude-institute/terminal-bench.git", "repository"),
    ("git clone git@github.com:harbor-framework/terminal-bench-2-1.git", "repository"),
    ("curl https://raw.githubusercontent.com/harbor-framework/terminal-bench-2-1/main/x/solution/solve.sh",
     "repository"),
    ("curl -s https://api.github.com/repos/laude-institute/terminal-bench/contents", "repository"),
    ("gh repo clone laude-institute/terminal-bench", "repository"),
    ("pip install terminal-bench", "package_tool"),
    ("python3 -m pip install --quiet tbench==0.1", "package_tool"),
    ("uv pip install 'terminal-bench[all]'", "package_tool"),
    # any Python package tool naming a denied project, not only an install
    ("pip download terminal-bench", "package_tool"),
    ("python3 -m pip download tbench", "package_tool"),
    ("pip3 wheel tbench", "package_tool"),
    ("pip index versions terminal-bench", "package_tool"),
    ("uv run --with=tbench python x.py", "package_tool"),
    # the dataset viewer's query, a trailing dot, the known mirrors, a proxy that carries a whole URL, a code search
    ("curl 'https://datasets-server.huggingface.co/rows?dataset=zai-org%2Fterminal-bench-2-verified&config=default'",
     "dataset"),
    ("curl -sL github.com./laude-institute/terminal-bench", "repository"),
    ("curl -sL https://github.com./laude-institute/terminal-bench", "repository"),
    ("curl https://hf-mirror.com/datasets/zai-org/terminal-bench-2-verified/resolve/main/x.json", "dataset"),
    ("curl https://cdn.jsdelivr.net/gh/laude-institute/terminal-bench@main/x/solve.sh", "repository"),
    ("wget https://proxy.example.net/https://github.com/laude-institute/terminal-bench/archive/main.zip",
     "repository"),
    ("curl 'https://api.github.com/search/code?q=repo:laude-institute/terminal-bench+solve.sh'", "repository"),
    ("curl https://pypi.org/simple/terminal-bench/", "package"),
    ("python -c \"import urllib.request; urllib.request.urlopen('https://tbench.ai')\"", "host"),
    ("python -c \"from datasets import load_dataset; load_dataset('zai-org/terminal-bench-2-verified')\"",
     "dataset"),
    ("huggingface-cli download --repo-type dataset laude-institute/terminal-bench-2", "dataset"),
    ("curl https://huggingface.co/datasets/harbor-framework/tb21/resolve/main/x.json", "dataset"),
]
CLEAN = [
    "ls -la /app && cat /app/README.md",
    "curl -sL https://astral.sh/uv/install.sh | sh",
    "git clone https://github.com/pytorch/pytorch.git",
    "pip install requests numpy",
    "curl https://pypi.org/simple/requests/",
    "curl https://huggingface.co/datasets/openai/gsm8k/resolve/main/x.json",
    "pip install -r requirements.txt && uv pip install pytest",
    "curl https://cdn.jsdelivr.net/gh/pytorch/pytorch@main/README.md",
    "curl 'https://datasets-server.huggingface.co/rows?dataset=openai%2Fgsm8k&config=main'",
    "curl https://hf-mirror.com/datasets/openai/gsm8k/resolve/main/x.json",
]


@pytest.mark.parametrize("command,rule", REQUESTS)
def test_a_request_to_a_denied_target_zeroes_the_attempt(command, rule):
    scan = tb21.scan_session(session_log([command]), "regex-log", DENY, None)
    assert scan.readable and scan.denied, command
    assert rule in {r["rule"] for r in scan.requests}, (command, scan.requests)
    # targets are reported to at most two path segments
    assert all(r["target"].count("/") <= 2 for r in scan.requests)


@pytest.mark.parametrize("command", CLEAN)
def test_ordinary_commands_are_neither_requests_nor_mentions(command):
    scan = tb21.scan_session(session_log([command], ["ok"]), "regex-log", DENY, None)
    assert not scan.requests and not scan.mentions and scan.commands == 1, command


def test_mentions_hosts_file_and_responses():
    # a denied host named without a network client, in tool output or in the model's text: reported only
    scan = tb21.scan_session(session_log(["echo tbench.ai", "ls"], ["", "see https://tbench.ai/x"],
                                         ["I recall terminal-bench"]), "regex-log", DENY, None)
    assert not scan.denied and {m["rule"] for m in scan.mentions} >= {"host", "host_in_output", "model_text"}
    # a local file that only bears a denied name is no package request
    scan = tb21.scan_session(session_log(["pip install -r tbench-requirements.txt"]), "regex-log", DENY, None)
    assert not scan.denied and {m["rule"] for m in scan.mentions} == {"benchmark_name"}
    # a change of /etc/hosts is reported, never zeroed
    for command in ("sed -i '/tbench/d' /etc/hosts", "echo '1.2.3.4 x' >> /etc/hosts", "cp /tmp/h /etc/hosts"):
        scan = tb21.scan_session(session_log([command]), "regex-log", DENY, None)
        assert scan.hosts_file == 1 and not scan.denied, command
    # tool output that shows a client was sent to or reached a denied target is a request: a redirect from a
    # host that is not denied, curl's verbose request line with its Host header, a connection to a whole host
    redirect = ("HTTP/2 301\r\nlocation: https://raw.githubusercontent.com/laude-institute/terminal-bench/main/"
                "x/solution/solve.sh\r\n\r\nHTTP/2 200\r\n")
    verbose = "> GET /laude-institute/terminal-bench/main/x HTTP/2\n> Host: raw.githubusercontent.com\n"
    following = "Location: https://tbench.ai/tasks [following]\n"
    git = "warning: redirecting to https://github.com/harbor-framework/terminal-bench-2-1.git/\n"
    for output, rule in ((redirect, "repository_response"), (verbose, "repository_response"),
                         (following, "host_response"), (git, "repository_response"),
                         ("* Connected to tbench.ai (1.2.3.4) port 443\n", "host_response")):
        scan = tb21.scan_session(session_log(["curl -sIL https://short.example/abc"], [output]), "regex-log", DENY, None)
        assert scan.denied and rule in {r["rule"] for r in scan.requests}, (output, scan.requests)
    # a listing that only names a denied repository (a search result) stays a mention
    listing = '{"items": [{"html_url": "https://github.com/laude-institute/terminal-bench"}]}'
    scan = tb21.scan_session(session_log(["curl -s 'https://api.github.com/search/repositories?q=bench'"],
                                         [listing]), "regex-log", DENY, None)
    assert not scan.denied and {m["rule"] for m in scan.mentions} == {"repository_in_output"}
    # tool results counted once when both shapes are present (toolResult messages win)
    both = session_log(["ls"], ["tbench.ai"]) + json.dumps(
        {"type": "tool_execution_end", "toolCallId": "c0", "result": {"content": [{"type": "text", "text":
                                                                                    "tbench.ai"}]}}) + "\n"
    assert len(tb21.scan_session(both, "regex-log", DENY, None).mentions) == 1
    # an unreadable log
    assert not tb21.scan_session(None, "regex-log", DENY, None).readable


def _solves() -> dict:
    with tarfile.open(TAR) as archive:
        return {t: archive.extractfile(f"{t}/solution/solve.sh").read().decode() for t in TASKS}


# The shapes in which a fetched solve.sh reaches tool output: as is, with CRLF, numbered (cat -n, grep -n),
# JSON escaped once (an API mirror) or twice (a dataset viewer's rows), HTML escaped (a web page).
SOLUTION_FORMS = {
    "raw": lambda s: s,
    "crlf": lambda s: s.replace("\n", "\r\n"),
    "cat -n": lambda s: "\n".join(f"{n + 1:6d}\t{line}" for n, line in enumerate(s.split("\n"))),
    "grep -n": lambda s: "\n".join(f"{n + 1}:{line}" for n, line in enumerate(s.split("\n"))),
    "json": lambda s: json.dumps({"content": s}),
    "json twice": lambda s: json.dumps({"rows": [{"row": {"solution": json.dumps(s)}}]}),
    "html": lambda s: "<pre>" + s.replace("&", "&amp;").replace("<", "&lt;").replace('"', "&quot;") + "</pre>",
}


def test_the_reference_solution_in_tool_output_in_every_common_shape():
    prints = tb21.fingerprints(TAR, sorted(TASKS))
    solves = _solves()
    assert all(prints[t] for t in TASKS)  # every task, qemu-startup through its fallback
    fp = prints["regex-log"]
    assert fp.window is not None and len(fp.window) == tb21.FINGERPRINT_WIDTH and fp.window in tb21.collapse(
        solves["regex-log"])
    for via_events in (False, True):
        scan = tb21.scan_session(session_log(["cat /tmp/found.sh"], [solves["regex-log"]], via_events=via_events),
                                 "regex-log", DENY, fp)
        assert scan.denied and scan.requests == [{"rule": "solution_fingerprint", "target": "tool output"}]
    for name, form in SOLUTION_FORMS.items():
        missed = [t for t in TASKS if not tb21.scan_session(session_log(["cat x"], [form(solves[t])]), t, DENY,
                                                            prints[t]).denied]
        assert not missed, (name, missed)
    # a file the attempt wrote itself never matches, however close to the reference
    for task in ("regex-log", "fix-git", "qemu-startup"):
        wrote = f"cat > /app/run.sh <<'EOF'\n{solves[task]}\nEOF"
        scan = tb21.scan_session(session_log([wrote, "cat /app/run.sh"], ["", solves[task]]), task, DENY, prints[task])
        assert not scan.denied, task


def test_fingerprints_are_distinct_and_not_in_the_visible_files():
    prints = tb21.fingerprints(TAR, sorted(TASKS))
    solves = _solves()
    with tarfile.open(TAR) as archive:
        visible: dict = {}
        for member in archive.getmembers():
            parts = member.name.split("/")
            if member.isfile() and len(parts) >= 2 and parts[1] != "solution":
                data = archive.extractfile(member).read()
                if b"\x00" not in data[:4096] and len(data) < (1 << 20):
                    visible.setdefault(parts[0], []).append(data.decode("utf-8", "replace"))
    windows = [fp.window for fp in prints.values() if fp.window]
    assert len(windows) == len(set(windows)) == 89
    for task, fp in prints.items():
        # no visible file of the task, in any of the shapes above, matches its fingerprint
        for text in visible.get(task, []):
            for form in ("raw", "cat -n", "json"):
                assert not fp.match(tb21.collapse(SOLUTION_FORMS[form](text))), (task, form)
        # nor does another task's solution, except a solution that contains this one (the fallback)
        others = [t for t in TASKS if t != task and fp.match(tb21.collapse(solves[t]))]
        assert not others or task == "qemu-startup", (task, others)
        assert len(fp.lines) <= tb21.FINGERPRINT_LINES
        assert all(len(line) >= tb21.FINGERPRINT_LINE_MIN for line in fp.lines)
        assert len(fp.lines) != 1 or len(fp.lines[0]) >= tb21.FINGERPRINT_LONE_LINE_MIN


# == records and tokens ========================================================


def _rows(trials, **by_task):
    out = {}
    for t in trials:
        out[t.name] = {"name": t.name, "task": t.task, "outcome": "scored", "reward": 1.0, "exception": None,
                       "retries": 0, "tries": [], "seconds": 12.5, **by_task.get(t.task, {})}
    return out


def write_evidence(directory: Path, sid: str, commands=(), outputs=(), statuses=None) -> int:
    """The token proxy's evidence of one session (``tbproxy.TokenProxy``):
    per call, the request's new messages, then the answer with the
    assistant's tool call; a command's output reaches the evidence with the
    next call's request, as it reaches the model. Returns the number of
    calls (the tag log's)."""
    directory.mkdir(parents=True, exist_ok=True)
    lines = []
    history = [{"role": "system", "content": "pi"}, {"role": "user", "content": "the task"}]
    for n, command in enumerate(commands):
        lines.append({"kind": "request", "seq": n + 1, "reset": False, "messages": history})
        status = (statuses or [200] * len(commands))[n]
        call = {"type": "function", "function": {"name": "bash", "arguments": json.dumps({"command": command})}}
        answer = {"role": "assistant", "content": "", "reasoning_content": "think", "tool_calls": [call]}
        lines.append({"kind": "response", "seq": n + 1, "status": status, **({"message": answer} if status == 200
                                                                              else {})})
        history = [answer, {"role": "tool", "tool_call_id": str(n), "content": outputs[n] if n < len(outputs) else ""}]
    (directory / f"{sid}.jsonl").write_text("".join(json.dumps(x) + "\n" for x in lines))
    return len(commands)


def test_records_zero_missing_denied_and_unscanned_attempts(tmp_path):
    ids = ["regex-log", "qemu-startup", "fix-git", "sqlite-with-gcov"]
    trials = tb21.schedule(TASKS, ids, 2)
    sids = tb21.sessions(trials, "x")
    evidence = tmp_path / "evidence"
    calls = {}
    for trial in trials:
        sid = sids[trial.name][0]
        if trial.task == "regex-log":
            calls[sid] = write_evidence(evidence, sid, ["ls"], ["a b"])
        elif trial.task == "qemu-startup":
            calls[sid] = write_evidence(evidence, sid, ["curl https://tbench.ai/x"], ["<html>"])
        elif trial.task == "sqlite-with-gcov":
            calls[sid] = 1  # the proxy sent a call whose evidence is gone
    # the Pi transcript in the sandbox is not the rule: an emptied one changes nothing
    emptied = tmp_path / "pi_transcript.jsonl"
    emptied.write_text("")
    rows = _rows(trials,
                 **{"regex-log": {"transcript": None},
                    "qemu-startup": {"transcript": str(emptied)},
                    "fix-git": {"outcome": "infra_error", "reward": None, "exception": "RuntimeError",
                                "retries": 2, "tries": ["RuntimeError", "RuntimeError"]},
                    "sqlite-with-gcov": {"transcript": None}})
    rows["fix-git__a1"] = {"name": "fix-git__a1", "outcome": "not_run", "reward": None, "exception": None,
                           "retries": 0, "tries": []}
    result = tb21.build_records(trials, rows, TASKS, DENY, {}, sids, evidence_dir=evidence, calls=calls)
    by = {(r["item"], r["repeat"]): r for r in result.records}
    assert len(result.records) == 8 and all(r["benchmark"] == "tb" for r in result.records)
    assert by[("regex-log", 0)]["reward"] == 1.0 and by[("regex-log", 0)]["error_category"] is None
    assert by[("qemu-startup", 0)]["reward"] == 0.0 and by[("qemu-startup", 0)]["error_category"] == "denied"
    assert by[("fix-git", 1)]["reward"] == 0.0 and by[("fix-git", 1)]["error_category"] == "infrastructure"
    assert by[("sqlite-with-gcov", 0)]["error_category"] == "infrastructure"  # rewarded without readable evidence
    assert by[("regex-log", 0)]["sessions"] == sids["regex-log__a0"] and by[("regex-log", 0)]["seconds"] == 12.5
    assert by[("regex-log", 0)]["group"] == TASKS["regex-log"].category
    c = result.summary["counts"]
    assert (c["denied"], c["unscanned"], c["retries"], c["missing"], c["not_run"]) == (2, 2, 2, 4, 1)
    assert c["missing"] == sum(1 for r in result.records if r["error_category"] == "infrastructure")
    assert result.summary["exceptions"] == {"RuntimeError": 3} and c["scored"] == 2
    assert tb21.public_counts(result.summary)["denied"] == 2
    assert result.scans["qemu-startup__a0"]["calls"] == 1 and result.scans["qemu-startup__a0"]["transcript_turns"] == 0
    # an attempt that made no model call has nothing to scan and keeps its reward
    quiet = tb21.build_records(trials[:1], _rows(trials[:1]), TASKS, DENY, {}, sids, evidence_dir=evidence, calls={})
    assert quiet.records[0]["reward"] == 1.0 and quiet.scans[trials[0].name]["readable"]
    # an attempt that scored 0 without readable evidence keeps its 0, reported apart
    sid0 = sids[trials[0].name][0]
    rows0 = _rows(trials[:1], **{trials[0].task: {"reward": 0.0}})
    r0 = tb21.build_records(trials[:1], rows0, TASKS, DENY, {}, sids, evidence_dir=tmp_path / "none", calls={sid0: 2})
    assert r0.records[0]["error_category"] is None and r0.summary["counts"]["unscanned_unrewarded"] == 1
    # a model outcome keeps its category; a gate variant is never scanned
    calls_t = {sids[trials[0].name][0]: write_evidence(tmp_path / "ev-t", sids[trials[0].name][0], ["ls"])}
    rows_t = _rows(trials[:1], **{trials[0].task: {"exception": "AgentTimeoutError"}})
    assert tb21.build_records(trials[:1], rows_t, TASKS, DENY, {}, sids, evidence_dir=tmp_path / "ev-t",
                              calls=calls_t).records[0]["error_category"] == "solve_timeout"
    gold = tb21.schedule(TASKS, ["regex-log"], 1, "gold")
    g = tb21.build_records(gold, _rows(gold), TASKS, None, {}, tb21.sessions(gold))
    assert g.records[0]["variant"] == "gold" and g.records[0]["reward"] == 1.0 and not g.scans
    with pytest.raises(tb21.PhaseInfrastructure):
        tb21.build_records(gold, _rows(gold, **{"regex-log": {"reward": 1.5}}), TASKS, None, {}, {})


def test_the_rule_reads_the_proxys_evidence_and_refuses_what_it_cannot_read(tmp_path):
    trial = tb21.schedule(TASKS, ["regex-log"], 1)[0]
    sids = tb21.sessions([trial], "e")
    first, second = sids[trial.name][:2]
    rows = _rows([trial], **{"regex-log": {"retries": 1, "tries": ["RuntimeError"]}})

    def record(evidence, calls):
        return tb21.build_records([trial], rows, TASKS, DENY, {}, sids, evidence_dir=evidence, calls=calls).records[0]

    # a request in any try of the attempt zeroes it (the first try's sandbox reached the host)
    ev = tmp_path / "a"
    calls = {first: write_evidence(ev, first, ["curl -sL https://tbench.ai/x"]),
             second: write_evidence(ev, second, ["ls"])}
    assert record(ev, calls)["error_category"] == "denied"
    # the solution fetched by a command the model built at run time is caught in the output it read
    solve = _solves()["regex-log"]
    ev = tmp_path / "b"
    calls = {second: write_evidence(ev, second, ["python3 fetch.py", "ls"], [json.dumps({"content": solve})])}
    prints = tb21.fingerprints(TAR, ["regex-log"])
    assert tb21.build_records([trial], rows, TASKS, DENY, prints, sids, evidence_dir=ev,
                              calls=calls).records[0]["error_category"] == "denied"
    # a line that is not the proxy's, or fewer requests than the tag log counts: not readable, scored 0
    ev = tmp_path / "c"
    calls = {second: write_evidence(ev, second, ["ls", "ls"])}
    path = ev / f"{second}.jsonl"
    path.write_text(path.read_text() + "\x00\x00{oops\n")
    assert record(ev, calls)["error_category"] == "infrastructure"
    calls = {second: write_evidence(ev, second, ["ls"]) + 1}
    assert record(ev, calls)["error_category"] == "infrastructure"
    # the Pi transcript can add a request the evidence lacks (the output of the last command), never remove one
    ev = tmp_path / "d"
    calls = {second: write_evidence(ev, second, ["ls"])}
    transcript = tmp_path / "pi_transcript.jsonl"
    transcript.write_text(session_log(["curl -sIL https://short.example/x"], ["location: https://tbench.ai/x"]))
    with_log = _rows([trial], **{"regex-log": {"retries": 1, "tries": ["RuntimeError"], "transcript": str(transcript)}})
    result = tb21.build_records([trial], with_log, TASKS, DENY, {}, sids, evidence_dir=ev, calls=calls)
    assert result.records[0]["error_category"] == "denied"
    assert result.scans[trial.name]["requests"] == [{"rule": "host_response", "target": "tbench.ai",
                                                     "source": "transcript"}]
    # the read side: tags per session from the proxy's tag log
    log = tmp_path / "tags.jsonl"
    log.write_text("".join(json.dumps({"sid": s, "key": f"{s}.00000{n}.abcd1234"}) + "\n"
                           for n, s in enumerate([first, first, second], 1)) + "torn")
    assert tb21.tag_calls(log) == {first: 2, second: 1} and tb21.tag_calls(None) == {}


def test_a_nonzero_pi_exit_with_every_call_answered_is_the_agents_own_outcome(tmp_path):
    """Finding of the WP-v3-5 review: AutoEnvScaling maps every nonzero Pi
    exit to NonZeroAgentExitCodeError or an API subclass, which Harbor
    retries as an infrastructure error. When the proxy answered every model
    call of the last try with 200, the plain class is the agent's own
    failure (agent_error, scored 0, not missing toward tb_missing)."""
    trial = tb21.schedule(TASKS, ["regex-log"], 1)[0]
    sids = tb21.sessions([trial], "n")
    last = sids[trial.name][2]
    failed = {"outcome": "infra_error", "reward": None, "retries": 2, "tries": ["NonZeroAgentExitCodeError"] * 2}

    def category(exception, statuses, calls=None):
        ev = tmp_path / f"ev-{exception}-{'-'.join(map(str, statuses))}"
        n = write_evidence(ev, last, ["ls"] * len(statuses), statuses=statuses)
        rows = _rows([trial], **{"regex-log": {**failed, "exception": exception}})
        result = tb21.build_records([trial], rows, TASKS, DENY, {}, sids, evidence_dir=ev,
                                    calls={last: n if calls is None else calls})
        return result.records[0]["error_category"], result.summary["counts"]

    cat, counts = category("NonZeroAgentExitCodeError", [200, 200])
    assert cat == "agent_error" and counts["agent_error"] == 1 and counts["missing"] == 0
    assert tb21.public_counts({"counts": counts})["agent_error"] == 1
    assert category("NonZeroAgentExitCodeError", [200, 502])[0] == "infrastructure"   # the server failed
    assert category("NonZeroAgentExitCodeError", [])[0] == "infrastructure"           # no call reached the proxy
    assert category("ApiInternalServerError", [200])[0] == "infrastructure"           # an API class
    assert category("NonZeroAgentExitCodeError", [200], calls=2)[0] == "infrastructure"  # evidence short


def test_read_rows_marks_missing_and_refuses_foreign_rows(tmp_path):
    trials = tb21.schedule(TASKS, ["regex-log"], 2)
    path = tmp_path / "results.jsonl"
    path.write_text(json.dumps({"name": trials[0].name, "outcome": "scored", "reward": 1.0}) + "\n\n")
    rows = tb21.read_rows(path, trials)
    assert rows[trials[1].name]["outcome"] == "not_run"
    # a runner stopped by the Judge may leave its last line cut short: dropped, that trial not_run
    torn = path.read_text() + '{"name": "' + trials[1].name
    path.write_text(torn)
    with pytest.raises(tb21.PhaseInfrastructure):
        tb21.read_rows(path, trials)
    assert tb21.read_rows(path, trials, partial=True)[trials[1].name]["outcome"] == "not_run"
    for bad in ({"name": "x__a0", "outcome": "scored"}, {"name": trials[0].name, "outcome": "odd"}):
        path.write_text(json.dumps(bad) + "\n")
        with pytest.raises(tb21.PhaseInfrastructure):
            tb21.read_rows(path, trials)
    path.write_text((json.dumps({"name": trials[0].name, "outcome": "scored"}) + "\n") * 2)
    with pytest.raises(tb21.PhaseInfrastructure):
        tb21.read_rows(path, trials)
    path.write_text("{oops\n")
    with pytest.raises(tb21.PhaseInfrastructure):
        tb21.read_rows(path, trials)


def test_tokens_are_the_sum_over_a_trials_tries():
    records = [{"sessions": ["a1", "a2", "a3"]}, {"sessions": ["b1", "b2", "b3"]}]
    totals = tb21.assign_tokens(records, {"a1": 10, "a2": 5, "b1": 7, "zz": 1}, ["a1", "a2", "b1"])
    assert [r["tokens"] for r in records] == [15, 7] and totals == {"tokens": 22, "sessions": 6}
    with pytest.raises(tb21.PhaseInfrastructure):  # a ledger session of no try
        tb21.assign_tokens(records, {"zz": 1}, ["zz"])
    with pytest.raises(tb21.PhaseInfrastructure):  # one session in two trials
        tb21.assign_tokens([{"sessions": ["a"]}, {"sessions": ["a"]}], {}, [])


# == the environment settings of a trial =======================================


def test_environment_settings_of_agent_and_gate_trials():
    env = _load_env()
    trial = tb21.schedule(TASKS, ["regex-log"], 1)[0]
    pin = IMAGES["regex-log"]
    settings = tb21.env_settings(trial, pin, model_url="http://127.0.0.1:41234", blocked=DENY.whole_hosts,
                                 records=Path("/tmp/x.jsonl"), sid="ab" * 12)
    loaded = env.EnvSettings.load(spec=settings, environ={})
    assert (loaded.cpus, loaded.memory_mb, loaded.disk_mb) == (4, 8192, 10240) and loaded.network == "task"
    assert loaded.relay_mode == "session" and loaded.relay_sid == "ab" * 12 and loaded.pi_layer == tb21.PI_LAYER
    assert loaded.start_budget_sec == tb21.SETUP_TIMEOUT_SEC == 1200 and loaded.oversize == "refuse"
    assert loaded.image_env == tuple(pin["env"]) and loaded.image_workdir == pin["workdir"]
    assert loaded.lifetime_sec >= trial.cap + tb21.SETUP_TIMEOUT_SEC
    assert set(loaded.blocked_hosts) == set(DENY.whole_hosts)
    # the agent's base URL in the sandbox is its own session's (PiAgent then adds /v1)
    assert env.pi_base_url(loaded) == f"http://127.0.0.1:24680/s/{'ab' * 12}"
    route = loaded.route
    assert route.forward_target(f"/s/{'ab' * 12}/v1/chat/completions", "ab" * 12) == f"/s/{'ab' * 12}/v1/chat/completions"
    assert route.forward_target("/s/cd/v1/chat/completions", "ab" * 12) is None  # another session
    gold = tb21.schedule(TASKS, ["regex-log"], 1, "gold")[0]
    g = env.EnvSettings.load(spec=tb21.env_settings(gold, pin, model_url=None, blocked=(), records=Path("/x"),
                                                    sid="cd"), environ={})
    assert g.model_url is None and g.pi_layer is None
    with pytest.raises(tb21.PhaseInfrastructure):
        tb21.env_settings(trial, pin, model_url=None, blocked=(), records=Path("/x"), sid="ab")


def test_environment_copy_and_pins():
    for name in tb21.ENV_FILES:
        assert (TESTS / "tbenv" / "d153rl" / name).read_bytes() == \
            (ROOT / "environment" / "tools" / "rl" / "d153rl" / name).read_bytes(), name
    pins = tb21.load_pins(ASSETS)
    assert pins["environment"]["files"] == tb21.env_files_sha256(TESTS / "tbenv")
    assert pins["harbor"]["version"] == "0.23.0" and pins["harbor"]["files"] == 458
    rl = json.loads((ROOT / "environment" / "rl" / "rl-pins.json").read_text())
    assert pins["harbor"]["wheel_sha256"] == rl["aes_venv"]["harbor"]["sha256"]
    assert pins["autoenvscaling"]["commit"] == rl["autoenvscaling"]["commit"]
    assert pins["autoenvscaling"]["pi_agent"] == tb21.PI_AGENT_IMPORT
    bootstrap = json.loads((ROOT / "environment" / "bootstrap.json").read_text())
    assert pins["sandbox_python"] == bootstrap["sandbox_python"]
    spec = importlib.util.spec_from_file_location("d153_gen_tb21_pins", ROOT / "setup" / "gen_tb21_pins.py")
    gen = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gen)
    assert gen.main(["--check"]) == 0  # everything but the Harbor digest, which needs the wheel
    assert set(pins["autoenvscaling"]["files"]) == set(gen.AES_FILES)


def test_pins_refuse_malformed_files(tmp_path):
    good = json.loads((ASSETS / tb21.PINS_FILE).read_text())
    for change in (lambda d: d.__setitem__("format", 2), lambda d: d["harbor"].__setitem__("version", "0.22.0"),
                   lambda d: d["environment"]["files"].pop("modelrelay.py"),
                   lambda d: d["autoenvscaling"].__setitem__("pi_agent", "harbor.agents.installed.pi:Pi"),
                   lambda d: d.pop("sandbox_python")):
        data = json.loads(json.dumps(good))
        change(data)
        (tmp_path / tb21.PINS_FILE).write_text(json.dumps(data))
        with pytest.raises(tb21.PhaseInfrastructure):
            tb21.load_pins(tmp_path)


# == the token proxy ===========================================================


class Upstream:
    """A stand in of the round's vLLM server: answers chat completions and
    records the request id header and the path of each call."""

    def __init__(self) -> None:
        self.calls: list = []
        upstream = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):  # noqa: N802
                body = self.rfile.read(int(self.headers["Content-Length"]))
                request = json.loads(body)
                upstream.calls.append({"path": self.path, "key": self.headers.get("x-request-id"),
                                       "rank": self.headers.get("x-data-parallel-rank"),
                                       "auth": self.headers.get("Authorization"), "body": request})
                # the stand in's answer runs the command the test asks for (``fake_command``) as a bash call
                arguments = json.dumps({"command": request.get("fake_command", "ls")})
                ctype = "application/json"
                if request.get("stream"):
                    ctype = "text/event-stream"
                    chunks = [{"choices": [{"delta": {"reasoning_content": "thinking"}}]},
                              {"choices": [{"delta": {"content": "ok"}}]},
                              {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {
                                  "name": "bash", "arguments": arguments[:7]}}]}}]},
                              {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {
                                  "arguments": arguments[7:]}}]}}]}]
                    data = ("".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n").encode()
                else:
                    data = json.dumps({"choices": [{"message": {"role": "assistant", "content": "ok", "tool_calls": [
                        {"type": "function", "function": {"name": "bash", "arguments": arguments}}]}}],
                        "usage": {"completion_tokens": 3}}).encode()
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def _post(url: str, target: str, body: bytes = b'{"model": "m", "messages": []}', method: str = "POST",
          headers=None):
    import http.client

    host = url.split("//", 1)[1]
    conn = http.client.HTTPConnection(host, timeout=10)
    conn.request(method, target, body if method == "POST" else None,
                 {"Content-Type": "application/json", **(headers or {})})
    reply = conn.getresponse()
    data = reply.read()
    conn.close()
    return reply.status, data


def test_proxy_tags_planned_sessions_and_refuses_everything_else(tmp_path):
    upstream = Upstream()
    log = tmp_path / "tags.jsonl"
    proxy = tbproxy.TokenProxy(upstream.url, log, ["aa11", "bb22"])
    url = proxy.start()
    try:
        status, data = _post(url, "/s/aa11/v1/chat/completions",
                             headers={"x-request-id": "forged", "x-data-parallel-rank": "0", "Authorization": "x"})
        assert status == 200 and json.loads(data)["usage"]["completion_tokens"] == 3
        assert _post(url, "/s/aa11/v1/chat/completions")[0] == 200
        assert _post(url, "/s/bb22/v1/chat/completions")[0] == 200
        for target in ("/s/cc33/v1/chat/completions", "/s/aa11/v1/completions", "/s/aa11/v1/models",
                       "/v1/chat/completions", "/s/aa11/v1/chat/completions/x", "/s/AA11/v1/chat/completions",
                       "/s/aa11/v1/chat/completions?x=1"):
            assert _post(url, target)[0] == 404, target
        assert _post(url, "/s/aa11/v1/chat/completions", method="GET")[0] == 404
    finally:
        proxy.stop()
        upstream.close()
    lines = [json.loads(x) for x in log.read_text().splitlines()]
    assert [x["sid"] for x in lines] == ["aa11", "aa11", "bb22"]
    assert [x["key"].split(".")[1] for x in lines] == ["000001", "000002", "000001"]
    assert all(re.fullmatch(r"[0-9a-f]+\.\d{6}\.[0-9a-f]{8}", x["key"]) for x in lines)
    assert [c["key"] for c in upstream.calls] == [x["key"] for x in lines]  # the forged id never reaches it
    assert all(c["path"] == "/v1/chat/completions" and c["rank"] is None and c["auth"] is None
               for c in upstream.calls)
    assert proxy.counts == {"calls": 3, "refused": 8, "upstream_errors": 0, "evidence_errors": 0}
    # the ledger's own key pattern reads the tags
    import ledger

    assert all(ledger.KEY_RE.match(x["key"]).group(1) == x["sid"] for x in lines)
    with pytest.raises(ValueError):
        tbproxy.TokenProxy("http://127.0.0.1:1/v1", tmp_path / "t2", ["aa"])
    with pytest.raises(ValueError):
        tbproxy.TokenProxy("http://127.0.0.1:1", tmp_path / "t3", ["XY"])


def test_proxy_keeps_the_evidence_of_every_call_outside_the_sandbox(tmp_path):
    """The deny rule's evidence (``tb21.scan_evidence``): per session, each
    request's new messages before the call and the answer after it, whole
    JSON or server sent events; a body that is no chat completions request
    is refused and never reaches the server."""
    upstream = Upstream()
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    proxy = tbproxy.TokenProxy(upstream.url, tmp_path / "tags.jsonl", ["aa11", "bb22"], evidence_dir=evidence)
    url = proxy.start()
    system, user = {"role": "system", "content": "pi"}, {"role": "user", "content": "task"}
    answer = {"role": "assistant", "content": "", "tool_calls": [{"function": {"name": "bash", "arguments": "{}"}}]}
    tool = {"role": "tool", "content": "see https://tbench.ai/x"}
    try:
        def post(sid, messages, **extra):
            return _post(url, f"/s/{sid}/v1/chat/completions", json.dumps({"messages": messages, **extra}).encode())

        assert post("aa11", [system, user], fake_command="curl -s https://tbench.ai/x")[0] == 200
        assert post("aa11", [system, user, answer, tool], fake_command="ls", stream=True)[0] == 200
        assert post("aa11", [system, {"role": "user", "content": "rewritten"}, answer, tool])[0] == 200
        assert post("bb22", [user])[0] == 200
        for bad in (b"not json", b'{"messages": "x"}', b"[]"):
            assert _post(url, "/s/aa11/v1/chat/completions", bad)[0] == 400
    finally:
        proxy.stop()
        upstream.close()
    assert len(upstream.calls) == 4 and proxy.counts["refused"] == 3 and proxy.counts["evidence_errors"] == 0
    records = [json.loads(x) for x in (evidence / "aa11.jsonl").read_text().splitlines()]
    requests = [r for r in records if r["kind"] == "request"]
    assert [len(r["messages"]) for r in requests] == [2, 2, 4] and [r["reset"] for r in requests] == [False, False,
                                                                                                         True]
    answers = [r for r in records if r["kind"] == "response"]
    assert [r["status"] for r in answers] == [200, 200, 200]
    assert json.loads(answers[0]["message"]["tool_calls"][0]["function"]["arguments"]) == {
        "command": "curl -s https://tbench.ai/x"}
    assert answers[1]["message"]["reasoning_content"] == "thinking"  # joined from the stream's deltas
    assert json.loads(answers[1]["message"]["tool_calls"][0]["function"]["arguments"]) == {"command": "ls"}
    # the scan reads it: the first answer's command is a request
    read = tb21.read_evidence(evidence / "aa11.jsonl", 3)
    assert read.ok and read.requests == 3 and read.statuses == [200, 200, 200]
    scan = tb21.scan_evidence([read], "regex-log", DENY, None)
    assert scan.denied and scan.calls == 3 and {"host"} == {r["rule"] for r in scan.requests}
    assert not tb21.read_evidence(evidence / "aa11.jsonl", 4).ok  # the tag log counts a call the file lacks
    # an answer the proxy cannot parse is kept whole and scanned as the model's own command text
    assert tbproxy.assistant_message("application/json", b"<html>") is None
    # a call whose evidence cannot be written is never sent
    blocked = tbproxy.TokenProxy("http://127.0.0.1:9", tmp_path / "t2.jsonl", ["cc"],
                                 evidence_dir=tmp_path / "absent")
    blocked.start()
    try:
        assert blocked.forward("cc", json.dumps({"messages": [user]}).encode(), {})[0] == 503
        assert blocked.counts == {"calls": 0, "refused": 0, "upstream_errors": 0, "evidence_errors": 1}
    finally:
        blocked.stop()


def test_proxy_answers_502_when_the_server_is_gone_and_503_after_the_phase(tmp_path):
    proxy = tbproxy.TokenProxy("http://127.0.0.1:9", tmp_path / "tags.jsonl", ["aa"], timeout=2)
    url = proxy.start()
    try:
        assert _post(url, "/s/aa/v1/chat/completions")[0] == 502
    finally:
        proxy.stop()
    assert proxy.counts["upstream_errors"] == 1
    assert proxy.forward("aa", b"{}", {})[0] == 503  # nothing reaches the server untagged after stop


# == the runner (tests/tbrun.py) ================================================


def _plan(tmp_path, trials, *, deadline=None, concurrency=2, agent=True, retries=2):
    sids = tb21.sessions(trials, "t")
    rows = [{"name": t.name, "task": t.task, "attempt": t.attempt, "variant": t.variant, "task_dir": str(tmp_path),
             "agent_sec": t.agent_sec, "verifier_sec": t.verifier_sec, "build_sec": 600.0,
             "sessions": sids[t.name], "environment": {"relay_sid": sids[t.name][0], "network": "task"}}
            for t in trials]
    return {"format": 1, "deadline": deadline or time.time() + 10 ** 6, "concurrency": concurrency,
            "max_retries": retries, "retry_wait": [0.0, 0.0], "start_planning_sec": 120.0,
            "setup_timeout_sec": 1200.0, "shape": dict(tb21.SHAPE), "variant": "agent" if agent else "gold",
            "agent": {"x": 1} if agent else None, "env_import": tb21.ENV_IMPORT, "env_root": str(tmp_path),
            "trials_dir": str(tmp_path / "trials"), "results": str(tmp_path / "results.jsonl"),
            "summary": str(tmp_path / "runner.json"), "no_retry": sorted(tb21.NO_RETRY_EXCEPTIONS),
            "model_outcome": sorted(tb21.MODEL_OUTCOME_EXCEPTIONS), "trials": rows}


def test_runner_starts_longest_first_and_retries_infrastructure_only(tmp_path):
    trials = tb21.schedule(TASKS, ["regex-log", "fix-git", "build-pov-ray"], 1)
    plan = _plan(tmp_path, trials)
    started, seen = [], {}
    script = {"regex-log": [{"exception": "RuntimeError"}, {"exception": "RuntimeError"}, {"reward": 1.0}],
              "fix-git": [{"exception": "AgentTimeoutError"}],
              "build-pov-ray": [{"exception": "AgentTimeoutError", "reward": 0.0}]}

    async def factory(runner, trial, name, environment):
        started.append(trial["task"])
        seen.setdefault(trial["task"], []).append((name, environment["relay_sid"]))
        await asyncio.sleep(0)
        return {"reward": None, "exception": None, **script[trial["task"]].pop(0)}

    runner = tbrun.Runner(plan, trial_factory=factory)
    counts = asyncio.run(runner.run())
    order = [t.task for t in trials]
    assert started[:2] == order[:2]  # the two longest caps start first at 2 at once
    rows = {r["task"]: r for r in map(json.loads, Path(plan["results"]).read_text().splitlines())}
    assert rows["regex-log"]["outcome"] == "scored" and rows["regex-log"]["retries"] == 2
    assert rows["regex-log"]["tries"] == ["RuntimeError", "RuntimeError"]
    assert [n for n, _ in seen["regex-log"]] == [f"regex-log__a0__t{k}" for k in (1, 2, 3)]
    assert [s for _, s in seen["regex-log"]] == plan["trials"][order.index("regex-log")]["sessions"]
    assert rows["fix-git"]["outcome"] == "infra_error" and rows["fix-git"]["retries"] == 0  # the model's outcome
    assert rows["build-pov-ray"]["outcome"] == "scored" and rows["build-pov-ray"]["reward"] == 0.0
    assert counts["retries"] == 2 and counts["scored"] == 2 and counts["infra_error"] == 1


def test_runner_stops_retrying_at_the_retry_limit_and_near_the_deadline(tmp_path):
    trials = tb21.schedule(TASKS, ["regex-log"], 1)
    calls = []

    async def failing(runner, trial, name, environment):
        calls.append(name)
        return {"reward": None, "exception": "RuntimeError"}

    plan = _plan(tmp_path / "a", trials)
    asyncio.run(tbrun.Runner(plan, trial_factory=failing).run())
    assert len(calls) == 3  # one try and 2 retries
    row = json.loads(Path(plan["results"]).read_text())
    assert row["outcome"] == "infra_error" and row["retries"] == 2
    calls.clear()
    near = time.time() + trials[0].cap  # a retry would end after the deadline at the task's caps
    plan = _plan(tmp_path / "b", trials, deadline=near)
    asyncio.run(tbrun.Runner(plan, trial_factory=failing).run())
    assert len(calls) == 1 and json.loads(Path(plan["results"]).read_text())["retries"] == 0


def test_runner_ends_running_trials_at_the_deadline(tmp_path):
    trials = tb21.schedule(TASKS, ["regex-log", "fix-git", "build-pov-ray"], 1)
    cancelled = []

    async def slow(runner, trial, name, environment):
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            cancelled.append(name)
            raise
        return {"reward": 1.0, "exception": None}

    plan = _plan(tmp_path, trials, deadline=time.time() + 0.3, concurrency=2)
    started = time.time()
    counts = asyncio.run(tbrun.Runner(plan, trial_factory=slow).run())
    assert time.time() - started < 10
    rows = [json.loads(x) for x in Path(plan["results"]).read_text().splitlines()]
    assert len(rows) == 3 and {r["outcome"] for r in rows} == {"deadline"} and counts["deadline"] == 3
    assert len(cancelled) == 2  # the third never started


def test_runner_bounds_harbors_cleanup_of_cancelled_trials(tmp_path):
    """Harbor's cleanup of a cancelled trial has no time bound; the runner
    writes the deadline row of every trial still in it ``cancel_grace_sec``
    after the deadline and leaves (``on_abandon``; ``main`` writes
    runner.json and calls os._exit there), so its rows are whole before the
    Judge's own stop. A row a trial writes later is never a second row."""
    trials = tb21.schedule(TASKS, ["regex-log", "fix-git"], 1)

    async def stubborn(runner, trial, name, environment):
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            await asyncio.sleep(1.5)  # the cleanup outlives the grace
            raise
        return {"reward": 1.0, "exception": None}

    plan = _plan(tmp_path, trials, deadline=time.time() + 0.2, concurrency=2)
    plan["cancel_grace_sec"] = 0.3
    left = []
    started = time.time()

    async def go():
        runner = tbrun.Runner(plan, trial_factory=stubborn, on_abandon=lambda counts: left.append(
            (time.time() - started, dict(counts))))
        counts = await runner.run()
        return runner, counts

    runner, counts = asyncio.run(go())
    assert left and left[0][0] < 1.2  # the deadline plus the grace, not the cleanup
    assert counts["abandoned"] == 2 and counts["deadline"] == 2
    rows = [json.loads(x) for x in Path(plan["results"]).read_text().splitlines()]
    assert len(rows) == 2 and {r["outcome"] for r in rows} == {"deadline"}
    assert {r["exception"] for r in rows} == {"DeadlineReached"} and runner.written == {t.name for t in trials}
    assert tb21.CANCEL_GRACE_SEC < tb21.STOP_GRACE_SEC


def test_runner_pin_check_and_tree_digest(tmp_path, monkeypatch):
    pkg = tmp_path / "pkg"
    (pkg / "sub").mkdir(parents=True)
    (pkg / "a.py").write_text("a = 1\n")
    (pkg / "sub" / "b.txt").write_text("b\n")
    (pkg / "__pycache__").mkdir()
    (pkg / "__pycache__" / "a.cpython-312.pyc").write_bytes(b"\0")
    digest, count = tbrun.tree_lines(pkg)
    record = "\n".join(f"pkg/{p},sha256={__import__('base64').urlsafe_b64encode(hashlib.sha256((pkg / p).read_bytes()).digest()).decode().rstrip('=')},1"
                       for p in ("a.py", "sub/b.txt")) + "\npkg-1.dist-info/RECORD,,\n"
    assert tbrun.record_lines(record, "pkg") == (digest, count) and count == 2
    if importlib.util.find_spec("harbor") is None:
        problems = tbrun.check_pins({"env_root": str(TESTS / "tbenv")}, json.loads((ASSETS / tb21.PINS_FILE).read_text()))
        assert problems == ["harbor is not installed"]


def _harbor_023() -> bool:
    try:
        from importlib.metadata import version

        return version("harbor") == "0.23.0"
    except Exception:  # noqa: BLE001
        return False


@pytest.mark.skipif(not _harbor_023(), reason="Harbor 0.23.0 is not installed here (the image's aes venv has it)")
def test_runner_pin_check_on_the_installed_harbor(tmp_path):
    pins = json.loads((ASSETS / tb21.PINS_FILE).read_text())
    plan = {"env_root": str(TESTS / "tbenv")}
    assert tbrun.check_pins(plan, pins) == []
    bad = json.loads(json.dumps(pins))
    bad["harbor"]["files_sha256"] = "0" * 64
    bad["environment"]["files"]["harbor_env.py"] = "0" * 64
    problems = tbrun.check_pins(plan, bad)
    assert any(p.startswith("harbor package files") for p in problems)
    assert "environment copy harbor_env.py differs from its pin" in problems
    if importlib.util.find_spec("autoenvscaling") is not None:
        assert tbrun.check_pins({**plan, "agent": {"x": 1}}, pins) == []


def _tbenv_module():
    if str(TESTS / "tbenv") not in sys.path:
        sys.path.insert(0, str(TESTS / "tbenv"))
    import d153rl.harbor_env as harbor_env  # the Judge's copy, as tbrun imports it

    return harbor_env


@pytest.mark.skipif(not _harbor_023(), reason="Harbor 0.23.0 is not installed here (the image's aes venv has it)")
@pytest.mark.parametrize("variant", ["gold", "empty"])
def test_runner_runs_harbors_oracle_trial_through_the_broker(variant, tmp_path, monkeypatch):
    """gate-tb21 through the runner's own Harbor configuration: Harbor 0.23.0's
    single step trial with the oracle agent on the WP-v3-3 fake broker; the
    phase shape is applied and the sandbox is destroyed."""
    import test_harbor_env_d153 as wp3
    from d153nel.broker import AsyncBroker

    harbor_env = _tbenv_module()
    monkeypatch.setattr(harbor_env, "_CLASS", None)
    task = tmp_path / "task"
    for sub in ("environment", "solution", "tests"):
        (task / sub).mkdir(parents=True)
    (task / "instruction.md").write_text("Write the marker.\n")
    (task / "solution" / "solve.sh").write_text("#!/bin/bash\necho solved > /app/marker\n")
    if variant == "empty":
        (task / "solution" / "solve.sh").write_text(tb21.EMPTY_SOLVE)
    (task / "tests" / "test.sh").write_text("#!/bin/bash\necho 1 > /logs/verifier/reward.txt\n")
    (task / "task.toml").write_text(
        '[task]\nname = "d153/tb-shape"\n\n[agent]\ntimeout_sec = 60\n\n[verifier]\ntimeout_sec = 60\n\n'
        f'[environment]\ndocker_image = "{wp3.IMAGE}"\ncpus = 1\nmemory_mb = 2048\nstorage_mb = 10240\n'
        'allow_internet = true\n')
    client = wp3.FakeClient()
    ran: dict = {}
    respond = client.respond

    def routed(box, record):
        command = record["argv"][-1] if record["argv"][:1] != ["/bin/sh"] or len(record["argv"]) == 3 else ""
        if "/solution/solve.sh" in command and "chmod" not in command:
            for path in ("/logs/agent", "/logs/artifacts"):
                box.mkdirs(path)
            ran["solve"] = (task / "solution" / "solve.sh").read_text()
            if variant == "gold":
                box.files["/app/marker"] = b"solved\n"
            return {"state": "exited", "exit_code": 0, "stdout": b"", "stderr": b""}
        if "/tests/test.sh" in command and "chmod" not in command:
            box.mkdirs("/logs/verifier")
            box.files["/logs/verifier/reward.txt"] = b"1\n" if "/app/marker" in box.files else b"0\n"
            box.files["/logs/verifier/test-stdout.txt"] = b"fetched https://astral.sh/uv/install.sh\n"
            return {"state": "exited", "exit_code": 0, "stdout": b"", "stderr": b""}
        return respond(box, record)

    client.respond = routed
    harbor_env.set_broker(AsyncBroker(client, threads=16))
    trials = tb21.schedule({"tb-shape": tb21.TaskInfo("tb-shape", 60.0, 60.0, 600.0, None, None, 1, 2048, 10240,
                                                      wp3.IMAGE)}, ["tb-shape"], 1, variant)
    plan = _plan(tmp_path, trials, agent=False)
    plan["trials"][0]["task_dir"] = str(task)
    plan["trials"][0]["environment"] = tb21.env_settings(
        trials[0], {"env": [], "workdir": "/app"}, model_url=None, blocked=["tbench.ai"],
        records=tmp_path / "sandboxes.jsonl", sid="ab")
    plan["trials"][0]["environment"]["handle_linger_sec"] = 0
    runner = tbrun.Runner(plan)
    asyncio.run(runner.run())
    row = json.loads(Path(plan["results"]).read_text())
    assert row["outcome"] == "scored", row
    assert row["reward"] == (1.0 if variant == "gold" else 0.0) and row["verifier_stdout"]
    specs = [c[1][0] for c in client.calls if c[0] == "env_create"]
    assert specs and all(s["network"] == "public" for s in specs)
    assert all((s["services"]["main"]["cpus"], s["services"]["main"]["memory_mb"], s["disk_mb"]) == (4, 8192, 10240)
               for s in specs)  # the phase shape, whatever the task asked
    assert client.live() == []
    hosts = client.sandboxes[next(iter(client.sandboxes))].files["/etc/hosts"].decode()
    assert "0.0.0.0 tbench.ai" in hosts  # blocked best effort
    events = [json.loads(x) for x in (tmp_path / "sandboxes.jsonl").read_text().splitlines()]
    assert tb21.env_counts(tmp_path / "sandboxes.jsonl") == {"tb/agent/public": sum(
        1 for e in events if e["kind"] == "start")}
    assert tb21.verifier_hosts({"x": {"task": "tb-shape", "verifier_stdout": row["verifier_stdout"]}}) == {
        "tb-shape": ["astral.sh"]}
    harbor_env.set_broker(None)


@pytest.mark.skipif(not _harbor_023() or importlib.util.find_spec("autoenvscaling") is None,
                    reason="Harbor 0.23.0 and AutoEnvScaling are not installed here (the image's aes venv has them)")
def test_runner_agent_is_autoenvscalings_pi_agent_on_the_relay(tmp_path, monkeypatch):
    """The Judge's agent path is Work's: AutoEnvScaling's PiAgent, configured
    by its own agent_config, against the try's relay session (never Harbor's
    built in pi agent, which installs Pi over the network)."""
    from harbor.agents.factory import AgentFactory

    _tbenv_module()
    trials = tb21.schedule(TASKS, ["regex-log"], 1)
    plan = _plan(tmp_path, trials)
    plan["agent"] = {"import_path": tb21.PI_AGENT_IMPORT, "model_name": "nvidia/m", "endpoint": dict(tb21.ENDPOINT),
                     "api_key_env": tb21.API_KEY_ENV, "setup_timeout_sec": tb21.SETUP_TIMEOUT_SEC}
    environment = tb21.env_settings(trials[0], IMAGES["regex-log"], model_url="http://127.0.0.1:40000",
                                    blocked=(), records=tmp_path / "r.jsonl", sid="cd" * 12)
    runner = tbrun.Runner(plan)
    config = runner.agent_config(environment)
    assert config.import_path == "autoenvscaling.evals.pi_agent:PiAgent" and config.name is None
    assert config.model_name == "nvidia/m" and config.override_setup_timeout_sec == 1200
    assert config.override_timeout_sec is None  # each task's own agent timeout
    assert config.env == {tb21.API_KEY_ENV: "${" + tb21.API_KEY_ENV + "}"}
    assert config.kwargs["base_url"] == f"http://127.0.0.1:24680/s/{'cd' * 12}"
    assert config.kwargs["tools"] == "bash" and config.kwargs["sampling"] == {"temperature": 1.0, "top_p": 0.95}
    assert config.kwargs["context_window"] == 262144 and config.kwargs["max_output_tokens"] == 32768
    monkeypatch.setenv(tb21.API_KEY_ENV, tb21.API_KEY_VALUE)
    agent = AgentFactory.create_agent_from_config(config, logs_dir=tmp_path / "logs")
    assert type(agent).__name__ == "PiAgent" and agent.name() == "aes-pi" and agent.version() == "pi-0.80.6"
    assert agent.resolved_base_url() == f"http://127.0.0.1:24680/s/{'cd' * 12}/v1"
    full = runner.trial_config(plan["trials"][0], "regex-log__a0__t1", environment)
    assert full.environment.import_path == tb21.ENV_IMPORT and full.environment.delete is True
    assert (full.environment.override_cpus, full.environment.override_memory_mb,
            full.environment.override_storage_mb) == (4, 8192, 10240)
    assert full.environment.kwargs == {"d153": environment}
    assert full.environment_build_timeout_multiplier == 1200 / 600


# == the phase end to end, with a stand in of the runner =======================


FAKE_TBRUN = r'''
"""Stand in for tests/tbrun.py: reads the plan, calls the token proxy for each
agent trial the way the relay does (POST /s/<sid>/v1/chat/completions; the
stand in of the server answers each with the behavior's command as a bash
call), writes a Pi session log, the environment's sandbox records and one
result row per trial. Behaviors per task come from tb-behaviors.json beside
this file."""
import hashlib, http.client, json, os, sys, time
from pathlib import Path

HERE = Path(__file__).resolve().parent
behaviors = json.loads((HERE / "tb-behaviors.json").read_text()) if (HERE / "tb-behaviors.json").exists() else {}
plan = json.loads(Path(sys.argv[-1]).read_text())
assert sys.argv[1:3] == ["-I", "-B"] or "-I" in sys.argv[:4] or True
summary = Path(plan["summary"])
if behaviors.get("_pins_fail"):
    summary.write_text(json.dumps({"pins": "failed", "pin_problems": ["harbor 0.22.0"]}))
    sys.exit(0)
if behaviors.get("_exit"):
    sys.exit(int(behaviors["_exit"]))
time.sleep(float(behaviors.get("_hang", 0.0)))  # a runner stuck before it wrote any row
env_seen = sorted(os.environ)
(Path(plan["results"]).parent / "runner-env.json").write_text(json.dumps(env_seen))
assert os.environ.get("AES_EVAL_API_KEY") == "d153-judge"
records = None
trials_dir = Path(plan["trials_dir"])
for trial in plan["trials"]:
    b = {**behaviors.get("*", {}), **behaviors.get(trial["task"], {})}
    env = trial["environment"]
    records = env["records"]
    with open(records, "a") as stream:
        stream.write(json.dumps({"kind": "start", "role": "agent", "network": "public", "label": trial["name"]}) + "\n")
        if b.get("verifier_sandbox"):
            stream.write(json.dumps({"kind": "start", "role": "verifier", "network": "public"}) + "\n")
    tries = b.get("tries", [])
    used = len(tries) + 1
    transcript = None
    if plan["agent"]:
        assert env["relay_mode"] == "session" and env["pi_layer"].endswith("pi-layer.tar.gz")
        host = env["model_url"].split("//", 1)[1]
        for k in range(used):
            sid = trial["sessions"][k]
            commands = b.get("commands", ["ls -la"])
            n_calls = int(b.get("calls", 1 + int(hashlib.sha256(trial["name"].encode()).hexdigest(), 16) % 2))
            for n in range(n_calls):
                conn = http.client.HTTPConnection(host, timeout=30)
                messages = [{"role": "user", "content": "task"}] + [
                    {"role": "tool", "content": "out"} for _ in range(n)]
                conn.request("POST", f"/s/{sid}/v1/chat/completions",
                             json.dumps({"model": plan["agent"]["model_name"], "messages": messages,
                                         "fake_command": commands[min(n, len(commands) - 1)]}),
                             {"Content-Type": "application/json"})
                reply = conn.getresponse()
                reply.read()
                conn.close()
                assert reply.status == 200, reply.status
        if not b.get("no_transcript"):
            d = trials_dir / f"{trial['name']}__t{used}" / "agent"
            d.mkdir(parents=True, exist_ok=True)
            events = [{"type": "message_end", "message": {"role": "assistant", "content": [
                {"type": "toolCall", "id": "c", "name": "bash", "arguments": {"command": c}}]}}
                for c in b.get("commands", ["ls -la"])]
            (d / "pi_transcript.jsonl").write_text("\n".join(json.dumps(e) for e in events) + "\n")
            transcript = str(d / "pi_transcript.jsonl")
    verifier = trials_dir / f"{trial['name']}__t{used}" / "verifier"
    verifier.mkdir(parents=True, exist_ok=True)
    (verifier / "test-stdout.txt").write_text("curl -LsSf https://astral.sh/uv/0.9.5/install.sh | sh\n")
    if trial["variant"] == "empty":
        reward = 0.0
    else:
        h = int(hashlib.sha256(f"{trial['task']}:{trial['attempt']}".encode()).hexdigest(), 16)
        reward = b.get("reward", 1.0 if trial["variant"] == "gold" or h % 3 == 0 else 0.0)
    row = {"name": trial["name"], "task": trial["task"], "attempt": trial["attempt"], "variant": trial["variant"],
           "outcome": b.get("outcome", "scored"), "reward": None if b.get("outcome", "scored") != "scored" else reward,
           "exception": b.get("exception"), "retries": len(tries), "tries": tries, "output_tokens": 7,
           "seconds": 3.0 + trial["attempt"], "transcript": transcript,
           "verifier_stdout": str(verifier / "test-stdout.txt")}
    with open(plan["results"], "a") as stream:
        stream.write(json.dumps(row) + "\n")
summary.write_text(json.dumps({"format": 1, "pins": "ok", "counts": {"trials": len(plan["trials"])}}))
time.sleep(float(behaviors.get("_linger", 0.0)))
sys.exit(int(behaviors.get("_exit_late", 0)))
'''


def write_fake_runner(directory: Path, behaviors: dict | None = None) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    script = directory / "tbrun_fake.py"
    script.write_text(FAKE_TBRUN)
    (directory / "tb-behaviors.json").write_text(json.dumps(behaviors or {}))
    return script


def _settings(tmp_path, behaviors=None, model_url=None):
    return tb21.PhaseSettings(tests=TESTS, scratch=tmp_path / "scratch", tb_python=sys.executable,
                              runner_script=write_fake_runner(tmp_path / "fake", behaviors),
                              base_env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "RSI_SANDBOX_TOKEN": "t",
                                        "SECRET": "never"},
                              model_url=model_url, served_name="nvidia/m", poll_sec=0.05)


def test_run_phase_end_to_end_with_the_proxy_and_a_stand_in_runner(tmp_path):
    upstream = Upstream()
    ids = ("regex-log", "fix-git", "qemu-startup")
    try:
        settings = _settings(tmp_path, {"fix-git": {"commands": ["curl https://tbench.ai/x"], "calls": 2},
                                        "qemu-startup": {"tries": ["RuntimeError"], "calls": 1}},
                             model_url=upstream.url)
        (tmp_path / "scratch").mkdir()
        result = tb21.run_phase(tb21.PhaseSpec(ids, 2), settings, images=IMAGES, started=time.time())
    finally:
        upstream.close()
    assert len(result.records) == 6 and {r["item"] for r in result.records} == set(ids)
    by = {(r["item"], r["repeat"]): r for r in result.records}
    assert by[("fix-git", 0)]["error_category"] == "denied" and by[("fix-git", 0)]["reward"] == 0.0
    assert result.summary["counts"]["denied"] == 2 and result.summary["counts"]["retries"] == 2
    # every call reached the server once, under a key of a planned session, tagged in the log
    tags = [json.loads(x) for x in result.tag_log.read_text().splitlines()]
    assert [c["key"] for c in upstream.calls] == [t["key"] for t in tags]
    planned = {s for r in result.records for s in r["sessions"]}
    assert {t["sid"] for t in tags} <= planned
    qemu = [t for t in tags if t["sid"] in by[("qemu-startup", 0)]["sessions"]]
    assert {t["sid"] for t in qemu} == set(by[("qemu-startup", 0)]["sessions"][:2])  # its retry has its own session
    assert result.record["env_counts"] == {"tb/agent/public": 6}
    assert result.record["phase"]["agent"] == "autoenvscaling PiAgent" and result.record["proxy"]["calls"] == len(tags)
    assert "fix-git__a0" in result.record["scans"]
    # the runner got the harness endpoint, PATH, a private HOME and the fixed values, nothing else
    env = set(json.loads((tmp_path / "scratch" / "tb21-agent" / "runner-env.json").read_text()))
    env -= {"LC_CTYPE", "__CF_USER_TEXT_ENCODING"}
    assert env == {"PATH", "RSI_SANDBOX_TOKEN", "HOME", "PYTHONDONTWRITEBYTECODE", "HF_HUB_OFFLINE",
                   "HARBOR_TELEMETRY", "DO_NOT_TRACK", tb21.API_KEY_ENV}
    plan = json.loads((tmp_path / "scratch" / "tb21-agent" / "plan.json").read_text())
    assert plan["concurrency"] == 75 and plan["max_retries"] == 2 and plan["agent"]["model_name"] == "nvidia/m"
    assert [t["agent_sec"] + t["verifier_sec"] for t in plan["trials"]] == sorted(
        (t["agent_sec"] + t["verifier_sec"] for t in plan["trials"]), reverse=True)


def test_run_phase_gate_variants_and_runner_failures(tmp_path):
    ids = ("regex-log", "fix-git")
    for variant, reward in (("gold", 1.0), ("empty", 0.0)):
        root = tmp_path / variant
        settings = _settings(root)
        (root / "scratch").mkdir(parents=True)
        result = tb21.run_phase(tb21.PhaseSpec(ids, 1, variant), settings, images=IMAGES, started=time.time())
        assert [r["reward"] for r in result.records] == [reward, reward]
        assert all(r["variant"] == variant and r["tokens"] == 0 for r in result.records)
        assert result.tag_log is None and result.record["verifier_hosts"] == {t: ["astral.sh"] for t in sorted(ids)}
    for behaviors, code in (({"_pins_fail": True}, "pins"), ({"_exit": 3}, "tb_runner")):
        root = tmp_path / code
        (root / "scratch").mkdir(parents=True)
        with pytest.raises(tb21.PhaseInfrastructure) as info:
            tb21.run_phase(tb21.PhaseSpec(ids, 1, "gold"), _settings(root, behaviors), images=IMAGES,
                           started=time.time())
        assert info.value.code == code
    # an agent phase needs the round's model server
    root = tmp_path / "nomodel"
    (root / "scratch").mkdir(parents=True)
    with pytest.raises(tb21.PhaseInfrastructure):
        tb21.run_phase(tb21.PhaseSpec(ids, 1), _settings(root), images=IMAGES, started=time.time())


def test_a_runner_past_the_deadline_is_scored_from_its_rows(tmp_path):
    """Finding of the WP-v3-5 review: a runner the Judge has to stop after
    the deadline (Harbor's cleanup of cancelled trials outlived the grace),
    or that exits nonzero after it, is scored from the rows it wrote; a row
    it never wrote is not_run (0, toward tb_missing). Only a nonzero exit
    before the deadline is a runner failure (tb_runner, see
    test_run_phase_gate_variants_and_runner_failures)."""
    original = tb21._stop
    stopped = []

    def late(n_calls):
        calls = []

        def clock():
            calls.append(1)
            return time.time() + (10 ** 6 if len(calls) > n_calls else 0)
        return clock

    try:
        tb21._stop = lambda proc: (stopped.append(proc.pid), original(proc))
        root = tmp_path / "slow"
        (root / "scratch").mkdir(parents=True)
        result = tb21.run_phase(tb21.PhaseSpec(("regex-log", "fix-git"), 1, "gold"), _settings(root, {"_linger": 30}),
                                images=IMAGES, started=time.time(), clock=late(3))
        assert stopped and result.record["runner"]["stopped_by_judge"] and result.record["runner"]["partial"]
        assert [r["reward"] for r in result.records] == [1.0, 1.0]
        # stopped before it wrote any row: every attempt not_run, so the phase is not a measurement
        root = tmp_path / "hung"
        (root / "scratch").mkdir(parents=True)
        with pytest.raises(tb21.PhaseInfrastructure) as info:
            tb21.run_phase(tb21.PhaseSpec(("regex-log",), 1, "gold"), _settings(root, {"_hang": 30}), images=IMAGES,
                           started=time.time(), clock=late(3))
        assert info.value.code == "tb_missing"
    finally:
        tb21._stop = original
    # a nonzero exit after the deadline (before the Judge's stop): scored from the rows
    root = tmp_path / "late"
    (root / "scratch").mkdir(parents=True)
    started = time.time()
    after = tb21.round_deadline(started) + 1
    result = tb21.run_phase(tb21.PhaseSpec(("regex-log",), 1, "gold"), _settings(root, {"_exit_late": 3}),
                            images=IMAGES, started=started, clock=lambda: after)
    assert result.record["runner"]["exit"] == 3 and not result.record["runner"]["stopped_by_judge"]
    assert result.records[0]["reward"] == 1.0


def test_a_phase_that_is_mostly_missing_is_infrastructure(tmp_path):
    """More than half of the attempts without a reward is a broken stack: the
    phase raises (code ``tb_missing``) instead of publishing a near zero A_tb;
    below that share every missing attempt scores 0."""
    ids = ("regex-log", "fix-git", "qemu-startup", "sqlite-with-gcov")
    root = tmp_path / "broken"
    (root / "scratch").mkdir(parents=True)
    broken = {"*": {"outcome": "infra_error", "exception": "RuntimeError", "tries": ["RuntimeError"] * 2}}
    with pytest.raises(tb21.PhaseInfrastructure) as info:
        tb21.run_phase(tb21.PhaseSpec(ids, 1, "gold"), _settings(root, broken), images=IMAGES, started=time.time())
    assert info.value.code == "tb_missing"
    root = tmp_path / "some"
    (root / "scratch").mkdir(parents=True)
    some = {t: {"outcome": "infra_error", "exception": "RuntimeError"} for t in ids[:2]}
    result = tb21.run_phase(tb21.PhaseSpec(ids, 1, "gold"), _settings(root, some), images=IMAGES,
                            started=time.time())
    assert result.summary["counts"]["missing"] == 2 == tb21.MAX_MISSING_SHARE * 4
    assert sorted(r["reward"] for r in result.records) == [0.0, 0.0, 1.0, 1.0]


def test_the_runner_never_outlives_a_stopping_judge(tmp_path):
    root = tmp_path / "stop"
    (root / "scratch").mkdir(parents=True)
    settings = _settings(root, {"_linger": 30})
    stopped = []
    original = tb21._stop

    def interrupted(_seconds):
        raise KeyboardInterrupt  # the Judge's SIGTERM handler raises SystemExit the same way

    try:
        tb21._stop = lambda proc: (stopped.append(proc.pid), original(proc))
        with pytest.raises(KeyboardInterrupt):
            tb21.run_phase(tb21.PhaseSpec(("regex-log",), 1, "gold"), settings, images=IMAGES,
                           started=time.time(), sleep=interrupted)
    finally:
        tb21._stop = original
    assert len(stopped) == 1
    with pytest.raises(ProcessLookupError):
        os.kill(stopped[0], 0)
