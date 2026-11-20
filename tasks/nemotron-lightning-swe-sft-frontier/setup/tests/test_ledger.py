"""WP6 tests: serving flags, vLLM 0.26.0 hook points, engine ledger and finalization.

Run from the task root: ``python -m pytest setup/tests/test_ledger.py``.
Offline by default (standard library and pytest). Opt in on the M1 rig:

* ``D153_VLLM026_PYTHON``: the interpreter of a CPU venv with ``vllm==0.26.0``.
  Then ``tests/serve.py --check-hooks`` runs in it (imports only, no engine,
  no GPU), and a scheduler simulation drives the real ``AsyncScheduler``
  through ``accounting.CountingScheduler`` on a tiny local config (no model
  weights, no executor, no engine).
"""

from __future__ import annotations

import hashlib
import http.client
import io
import json
import os
import random
import socket
import subprocess
import sys
import textwrap
import tokenize
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
TESTS = ROOT / "tests"
sys.path.insert(0, str(TESTS))

import accounting  # noqa: E402
import ledger  # noqa: E402
import serve  # noqa: E402

VLLM_PY = os.environ.get("D153_VLLM026_PYTHON", "")
OWN_FILES = [TESTS / "serve.py", TESTS / "accounting.py", TESTS / "ledger.py", Path(__file__)]


# ---------------------------------------------------------------- fakes of the vLLM structures used


class FakeOutput:
    def __init__(self, request_id, new_token_ids, finish_reason=None):
        self.request_id = request_id
        self.new_token_ids = new_token_ids
        self.finish_reason = finish_reason


class FakeOutputs:
    def __init__(self, outputs):
        self.outputs = outputs


class FakeRequest:
    def __init__(self, request_id):
        self.request_id = request_id


class FakeStatus:
    def __init__(self, name):
        self.name = name


class FakeBaseScheduler:
    """The parts of ``Scheduler`` the counting overrides rely on.

    ``update_from_output`` takes ``[(internal id, token ids, finish reason)]``
    and, like vLLM, skips requests that already finished; ``finish_requests``
    returns only requests that were still live.
    """

    def __init__(self, vllm_config=None, **kwargs):
        self.live: set[str] = set()
        self.shut = False

    def add(self, rid):
        self.live.add(rid)

    def update_from_output(self, scheduler_output, model_runner_output):
        outs = []
        for rid, tokens, reason in scheduler_output:
            if rid not in self.live:
                continue
            outs.append(FakeOutput(rid, list(tokens), reason))
            if reason is not None:
                self.live.discard(rid)
        return {0: FakeOutputs(outs)} if outs else {}

    def finish_requests(self, request_ids, finished_status):
        ids = [request_ids] if isinstance(request_ids, str) else list(request_ids)
        done = [FakeRequest(r) for r in ids if r in self.live]
        for request in done:
            self.live.discard(request.request_id)
        return done

    def shutdown(self):
        self.shut = True


class FakeState:
    def __init__(self, external):
        self.external_req_id = external


class FakeOutputProcessor:
    def __init__(self):
        self.request_states = {}

    def add_request(self, request, prompt, parent_req=None, request_index=0, queue=None):
        if request.request_id in self.request_states:
            return  # a streaming update of a known request
        self.request_states[request.request_id] = FakeState(request.external_req_id)


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def config(async_scheduling=True, dp_index=0):
    return SimpleNamespace(scheduler_config=SimpleNamespace(async_scheduling=async_scheduling),
                           parallel_config=SimpleNamespace(data_parallel_index=dp_index))


class Rig:
    """A ledger directory written by the real hook code over the fakes."""

    def __init__(self, tmp_path, monkeypatch, engines=1):
        self.dir = tmp_path / "ledger"
        self.dir.mkdir()
        monkeypatch.setenv(accounting.LEDGER_ENV, str(self.dir))
        self.clock = Clock()
        cls = accounting.build(FakeBaseScheduler, requires_async=True)
        cls._d153_clock = staticmethod(self.clock)
        self.engines = [cls(vllm_config=config(dp_index=i)) for i in range(engines)]
        self.fd = serve.open_identity_file(str(self.dir))
        self.op_cls = type("OP", (FakeOutputProcessor,), {})
        serve.install_identity_map(self.op_cls, self.fd)
        self.op = self.op_cls()
        self.tags = {"swe": tmp_path / "tags-swe.jsonl", "tb": tmp_path / "tags-tb.jsonl"}
        for path in self.tags.values():
            path.write_text("")
        self.seq: dict[str, int] = {}
        self.rng = random.Random(7)

    def key(self, sid, benchmark="swe"):
        self.seq[sid] = self.seq.get(sid, 0) + 1
        key = f"{sid}.{self.seq[sid]:06d}.{self.rng.getrandbits(32):08x}"
        with open(self.tags[benchmark], "a") as stream:
            stream.write(json.dumps({"sid": sid, "key": key, "t": self.clock.now}) + "\n")
        return key

    def admit(self, external, engine=0):
        internal = f"{external}-{self.rng.getrandbits(32):08x}"
        request = SimpleNamespace(request_id=internal, external_req_id=external)
        self.op.add_request(request, None)
        self.engines[engine].add(internal)
        return internal

    def call(self, sid, benchmark="swe", engine=0):
        key = self.key(sid, benchmark)
        return key, self.admit("chatcmpl-" + key, engine)

    def step(self, items, engine=0, advance=0.2):
        self.clock.now += advance
        return self.engines[engine].update_from_output(items, None)

    def abort(self, internal, engine=0, status="FINISHED_ABORTED"):
        return self.engines[engine].finish_requests([internal], FakeStatus(status))

    def account(self, **kwargs):
        identity, engines = ledger.ledger_files(self.dir)
        return ledger.account(engines, identity, {b: [p] for b, p in self.tags.items()}, **kwargs)

    def lines(self, engine=0):
        path = Path(self.engines[engine]._d153_ledger.path)
        return [json.loads(x) for x in path.read_text().splitlines()]


@pytest.fixture
def rig(tmp_path, monkeypatch):
    return Rig(tmp_path, monkeypatch)


# ---------------------------------------------------------------- flags (2.4, R24)


def test_readme_block_is_the_recorded_reference():
    assert hashlib.sha256(serve.README_SERVE_BLOCK.encode()).hexdigest() == serve.README_SERVE_BLOCK_SHA256


def test_reference_argv_applies_the_nemo_evaluator_substitutions():
    flags = serve.flag_map(serve.reference_argv())
    assert flags["<model>"] == serve.SERVED_NAME
    assert flags["--gpu-memory-utilization"] == "0.95"
    assert flags["--max-num-seqs"] == "32" and flags["--max-model-len"] == "262144"
    assert "--max-num-batched-tokens" not in flags
    assert flags["--data-parallel-backend"] == "ray"


def test_judge_flags_equal_reference_except_the_stated_exceptions():
    argv = serve.judge_argv("/workspace/merged")
    diff = serve.flag_diff(serve.reference_argv(), argv)
    assert set(diff) == set(serve.EXCEPTIONS)
    assert serve.check_flags(argv) == []
    flags = serve.flag_map(argv)
    assert flags["--served-model-name"] == serve.SERVED_NAME and flags["--port"] == "8000"
    assert flags["--model-loader-extra-config"] == '{"enable_multithread_load": true, "num_threads": 96}'
    assert flags["--tokenizer"] == "/opt/assets/lightning" and flags["--host"] == "127.0.0.1"
    assert flags["--scheduler-cls"] == "accounting.CountingScheduler"
    for absent in ("--generation-config", "--async-scheduling", "--no-async-scheduling", "--disable-log-stats",
                   "--data-parallel-backend", "--max-num-batched-tokens", "--distributed-executor-backend"):
        assert absent not in flags


@pytest.mark.parametrize("mutate", [
    lambda a: a + ["--no-async-scheduling"],
    lambda a: a + ["--generation-config", "vllm"],
    lambda a: [x if x != "32" else "64" for x in a],
    lambda a: [x for x in a if x != "--trust-remote-code"],
    lambda a: [x if x != "fp8" else "auto" for x in a],
    lambda a: a + ["--data-parallel-backend", "ray"],
    lambda a: [x if x != "/opt/assets/lightning" else "/workspace/merged" for x in a],
    lambda a: [x if x != "4" else "2" for x in a],
])
def test_any_other_flag_change_is_refused(mutate):
    assert serve.check_flags(mutate(serve.judge_argv("/workspace/merged")))


def test_vendored_gym_readme_matches_when_present():
    path = ROOT / "environment/tools/d153nel/gym/nemotron_recipes/lightning-3.5/instruct/README.md"
    if not path.is_file():
        pytest.skip("the Gym README copy (WP1) is not in the tree")
    data = path.read_bytes()
    assert hashlib.sha256(data).hexdigest() == serve.README_SHA256
    lines = data.decode().split("\n")
    assert "\n".join(lines[49:60]) + "\n" == serve.README_SERVE_BLOCK
    assert hashlib.sha256(("\n".join(lines[62:66]) + "\n").encode()).hexdigest() == serve.README_SUBSTITUTION_SHA256


def test_serve_env_drops_inherited_vllm_settings():
    base = {"PATH": "/usr/bin", "LD_LIBRARY_PATH": "/x", "VLLM_USE_RAY_V2_EXECUTOR_BACKEND": "0",
            "VLLM_RUST_FRONTEND_PATH": "/y", "HF_TOKEN": "t", "TRANSFORMERS_CACHE": "/z"}
    env = serve.serve_env(base, "/tmp/r/ledger", "/tmp/r", [str(i) for i in range(8)])
    assert env["PATH"] == "/usr/bin" and env["LD_LIBRARY_PATH"] == "/x"
    assert "VLLM_USE_RAY_V2_EXECUTOR_BACKEND" not in env and "VLLM_RUST_FRONTEND_PATH" not in env
    assert "HF_TOKEN" not in env and "TRANSFORMERS_CACHE" not in env
    assert env["VLLM_HOST_IP"] == "127.0.0.1" and env["NCCL_SOCKET_IFNAME"] == "lo" and env["GLOO_SOCKET_IFNAME"] == "lo"
    assert env["HF_HUB_OFFLINE"] == "1" and env["TRANSFORMERS_OFFLINE"] == "1"
    assert env["LIGHTNING_TOKEN_LEDGER"] == "/tmp/r/ledger" and env["CUDA_VISIBLE_DEVICES"] == "0,1,2,3,4,5,6,7"
    assert all(v.startswith("/tmp/r/") for k, v in env.items() if k.endswith(("_HOME", "_DIR", "_BASE")) or k == "TMPDIR")


def test_eight_distinct_gpus_required():
    assert serve.visible_devices({"CUDA_VISIBLE_DEVICES": "0,1,2,3,4,5,6,7"}) == [str(i) for i in range(8)]
    for bad in ("0,1,2,3", "0,1,2,3,4,5,6,6", "0,1,2,3,4,5,6,7,8"):
        with pytest.raises(serve.ServeInfrastructure):
            serve.visible_devices({"CUDA_VISIBLE_DEVICES": bad})


def test_queue_metrics_sum_over_engines():
    text = textwrap.dedent("""\
        # HELP vllm:num_requests_running Number of requests in model execution batches.
        vllm:num_requests_running{engine="0",model_name="m"} 2.0
        vllm:num_requests_running{engine="1",model_name="m"} 1.0
        vllm:num_requests_waiting{engine="0",model_name="m"} 0.0
        vllm:num_requests_waiting_by_reason{engine="0",model_name="m",reason="capacity"} 5.0
        """)
    assert serve.parse_queue_metrics(text) == {"running": 3.0, "waiting": 0.0}
    assert ledger.queue_depth(text) == (3.0, 0.0)


# ---------------------------------------------------------------- pins and the entry point


def _fake_vllm(tmp_path, content=b"x"):
    root = tmp_path / "site"
    for rel in serve.VLLM_PINS:
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_bytes(content + rel.encode())
    return root


def test_pins_detect_drift_missing_files_and_version(tmp_path, monkeypatch):
    root = _fake_vllm(tmp_path)
    good = {rel: hashlib.sha256((root / rel).read_bytes()).hexdigest() for rel in serve.VLLM_PINS}
    monkeypatch.setattr(serve, "VLLM_PINS", good)
    assert serve.verify_pins(root, "0.26.0") == good
    with pytest.raises(serve.ServeInfrastructure, match="required"):
        serve.verify_pins(root, "0.27.1")
    first = next(iter(good))
    (root / first).write_bytes(b"changed")
    with pytest.raises(serve.ServeInfrastructure, match="drifted"):
        serve.verify_pins(root, "0.26.0")
    (root / first).unlink()
    with pytest.raises(serve.ServeInfrastructure, match="missing"):
        serve.verify_pins(root, "0.26.0")


def test_pins_cover_every_hook_file():
    needed = {"vllm/v1/core/sched/scheduler.py", "vllm/v1/core/sched/async_scheduler.py", "vllm/config/scheduler.py",
              "vllm/v1/engine/output_processor.py", "vllm/v1/engine/input_processor.py",
              "vllm/entrypoints/serve/engine/serving.py", "vllm/entrypoints/generate/base/serving.py",
              "vllm/entrypoints/openai/chat_completion/serving.py", "vllm/v1/metrics/loggers.py"}
    assert needed <= set(serve.VLLM_PINS)
    assert all(len(v) == 64 and int(v, 16) >= 0 for v in serve.VLLM_PINS.values())


def test_paths_as_given_is_the_identity_while_active_and_restored_after():
    """The offline stand in of the parse check: inside, get_model_path returns
    its argument and records the call; on exit, also after an error, the
    original function is back."""
    def real(model, revision=None):
        raise AssertionError("the real offline resolution ran")

    module = SimpleNamespace(get_model_path=real)
    with serve.paths_as_given(module) as calls:
        assert module.get_model_path(serve.SERVED_NAME) == serve.SERVED_NAME
        assert module.get_model_path(serve.BASE_TOKENIZER, "abc") == serve.BASE_TOKENIZER
    assert calls == [(serve.SERVED_NAME, None), (serve.BASE_TOKENIZER, "abc")]
    assert module.get_model_path is real
    with pytest.raises(KeyError):
        with serve.paths_as_given(module):
            raise KeyError("boom")
    assert module.get_model_path is real


def test_paths_as_given_covers_only_the_engine_argument_step():
    """The stand in wraps exactly the two from_cli_args calls of the parse
    check, after the checks that keep it honest (the offline block is the
    only caller, an existing directory resolves to itself)."""
    source = (TESTS / "serve.py").read_text()
    block = ("        with paths_as_given(arg_utils) as resolved:\n"
             "            ea, eb = vars(AsyncEngineArgs.from_cli_args(reference)), "
             "vars(AsyncEngineArgs.from_cli_args(judge))\n"
             "        assert arg_utils.get_model_path is real\n")
    assert source.count("paths_as_given(") == 2 and block in source
    before = source[:source.index(block)]
    for needle in ('assert post_init.count("get_model_path(") == 2',
                   "assert EngineArgs.__post_init__.__globals__ is vars(arg_utils)",
                   "assert real(str(HERE)) == str(HERE)"):
        assert needle in before[before.rindex("def cli_parse():"):], needle


def test_entry_refuses_any_other_argv(monkeypatch, tmp_path):
    monkeypatch.setenv("VLLM_HOST_IP", "127.0.0.1")
    monkeypatch.setenv("LIGHTNING_TOKEN_LEDGER", str(tmp_path))
    argv = serve.judge_argv("/workspace/merged")
    with pytest.raises(serve.ServeInfrastructure, match="differs"):
        serve.main(argv + ["--enforce-eager"])
    with pytest.raises(serve.ServeInfrastructure, match="differs"):
        serve.main([x if x != "/opt/assets/lightning" else "/workspace/merged/tok" for x in argv])
    with pytest.raises(serve.ServeInfrastructure, match="--model"):
        serve.main(argv[2:])
    monkeypatch.setenv("VLLM_HOST_IP", "10.0.0.5")
    with pytest.raises(serve.ServeInfrastructure, match="VLLM_HOST_IP"):
        serve.main(argv)
    monkeypatch.setenv("VLLM_HOST_IP", "127.0.0.1")
    monkeypatch.setenv("LIGHTNING_TOKEN_LEDGER", str(tmp_path / "absent"))
    with pytest.raises(serve.ServeInfrastructure, match="LIGHTNING_TOKEN_LEDGER"):
        serve.main(argv)


def test_identity_map_hook_writes_one_line_per_new_request(tmp_path):
    fd = serve.open_identity_file(str(tmp_path))
    cls = type("OP", (FakeOutputProcessor,), {})
    original = serve.install_identity_map(cls, fd)
    assert cls.add_request.__wrapped__ is original
    op = cls()
    for rid, ext in (("chatcmpl-a-1", "chatcmpl-a"), ("chatcmpl-b-2", "chatcmpl-b"), ("chatcmpl-a-1", "chatcmpl-a")):
        op.add_request(SimpleNamespace(request_id=rid, external_req_id=ext), None)
    os.close(fd)
    lines = [json.loads(x) for x in (tmp_path / "identity.jsonl").read_text().splitlines()]
    assert set(lines[0]) == {"api"}
    assert lines[1:] == [{"map": "chatcmpl-a-1", "id": "chatcmpl-a"}, {"map": "chatcmpl-b-2", "id": "chatcmpl-b"}]
    with pytest.raises(FileExistsError):
        serve.open_identity_file(str(tmp_path))


FAKE_SERVER = textwrap.dedent('''\
    import http.server, sys
    port = int(sys.argv[sys.argv.index("--port") + 1])
    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            body = b"ok" if self.path == "/health" else (
                b'vllm:num_requests_running{engine="0"} 0.0\\nvllm:num_requests_waiting{engine="0"} 0.0\\n')
            self.send_response(200); self.end_headers(); self.wfile.write(body)
        def log_message(self, *a): pass
    http.server.HTTPServer(("127.0.0.1", port), H).serve_forever()
''')


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_serve_process_lifecycle_with_a_stand_in(tmp_path):
    script = tmp_path / "fake_serve.py"
    script.write_text(FAKE_SERVER)
    proc = serve.ServeProcess("/workspace/merged", tmp_path / "round", port=_free_port(), python=sys.executable,
                              script=str(script), devices=[str(i) for i in range(8)], base_env={"PATH": os.environ["PATH"]})
    proc.start()
    try:
        assert (tmp_path / "round" / "ledger").is_dir()
        assert proc.wait_ready(timeout=30, poll=0.1) < 30
        assert proc.queue_metrics() == {"running": 0.0, "waiting": 0.0}
        assert proc.argv()[1:3] == ["-I", str(script)]
    finally:
        problems = proc.stop(grace=5)
    assert problems == [] and not proc.alive()
    with pytest.raises(FileExistsError):
        serve.ServeProcess("/m", tmp_path / "round", devices=[str(i) for i in range(8)], python=sys.executable,
                           script=str(script)).start()


def test_serve_process_reports_startup_death(tmp_path):
    script = tmp_path / "dies.py"
    script.write_text("import sys; sys.exit(3)\n")
    proc = serve.ServeProcess("/m", tmp_path / "r", port=_free_port(), python=sys.executable, script=str(script),
                              devices=[str(i) for i in range(8)], base_env={"PATH": os.environ["PATH"]})
    proc.start()
    with pytest.raises(serve.ServeInfrastructure, match="exited"):
        proc.wait_ready(timeout=30, poll=0.1)
    proc.stop(grace=1)


# ---------------------------------------------------------------- counting scheduler (4.4)


def test_counting_class_shape():
    cls = accounting.build(FakeBaseScheduler, requires_async=True)
    assert cls.__name__ == "CountingScheduler" and cls.__module__ == "accounting"
    assert cls.__mro__[1] is accounting.CountingMixin and cls.__mro__[2] is FakeBaseScheduler


def test_counting_refuses_when_stock_choice_differs(tmp_path, monkeypatch):
    monkeypatch.setenv(accounting.LEDGER_ENV, str(tmp_path))
    cls = accounting.build(FakeBaseScheduler, requires_async=True)
    with pytest.raises(RuntimeError, match="stock scheduler"):
        cls(vllm_config=config(async_scheduling=False))
    monkeypatch.setenv(accounting.LEDGER_ENV, str(tmp_path / "absent"))
    with pytest.raises(accounting.LedgerWriteError):
        cls(vllm_config=config())


def test_completed_call_counts_every_returned_token(rig):
    key, rid = rig.call("aaaa000000000001")
    rig.step([(rid, [5], None)])           # first decode token
    rig.step([(rid, [6, 7], None)])        # two tokens in one step
    rig.step([(rid, [], None)])            # nothing returned (a discarded async frame)
    rig.step([(rid, [8], "stop")], advance=2.0)
    acc = rig.account()
    assert acc.keys[key] == 4 and acc.sessions["aaaa000000000001"] == 4
    assert acc.key_completed[key] and acc.finish_reasons == {"stop": 1}
    assert acc.never_admitted == [] and acc.untagged_requests == 0


def test_deltas_are_flushed_at_most_once_per_interval_and_at_finish(rig):
    _, a = rig.call("aaaa000000000001")
    _, b = rig.call("aaaa000000000002")
    for _ in range(4):
        rig.step([(a, [1], None), (b, [1], None)], advance=0.2)
    assert len(rig.lines()) == 1                       # header only, 0.8 s elapsed
    rig.step([(a, [1], None), (b, [1], None)], advance=0.3)
    deltas = rig.lines()[1:]
    assert sorted((x["id"], x["tokens"], x["finished"]) for x in deltas) == [(a, 5, False), (b, 5, False)]
    rig.step([(a, [1], "length")], advance=0.1)
    finish = {"id": a, "tokens": 1, "finished": True, "reason": "length"}
    assert rig.lines()[-1] == finish
    rig.engines[0].shutdown()                             # nothing pending: no new line
    assert rig.lines()[-1] == finish and rig.engines[0].shut


def test_shutdown_flushes_pending_deltas(rig):
    _, a = rig.call("aaaa000000000001")
    rig.step([(a, [1, 2, 3], None)], advance=0.1)
    rig.engines[0].shutdown()
    assert rig.lines()[-1] == {"id": a, "tokens": 3, "finished": False}


def test_cancelled_call_keeps_its_tokens(rig):
    key, rid = rig.call("bbbb000000000001")
    rig.step([(rid, [1, 2], None)])
    rig.step([(rid, [3], None)])
    done = rig.abort(rid)                  # client disconnect: AsyncLLM.abort -> finish_requests
    assert [r.request_id for r in done] == [rid]
    rig.step([(rid, [4], None)])           # in flight step after the abort: skipped by the scheduler
    assert rig.abort(rid) == []            # a second abort finds nothing
    acc = rig.account()
    assert acc.keys[key] == 3 and not acc.key_completed[key] and acc.cancelled_requests == 1
    assert rig.lines()[-1] == {"id": rid, "tokens": 3, "finished": True, "cancelled": True,
                               "status": "FINISHED_ABORTED"}


def test_never_admitted_key_is_zero(rig):
    ok, rid = rig.call("cccc000000000001")
    rig.step([(rid, [1, 1, 1], "stop")])
    rejected = rig.key("cccc000000000001")  # vLLM 400 for context overflow: no add_request
    acc = rig.account()
    assert acc.keys[rejected] == 0 and acc.never_admitted == [rejected]
    assert acc.sessions["cccc000000000001"] == 3 and not acc.key_completed[rejected]


def test_turn_budget_429_leaves_no_trace(rig):
    sid = "dddd000000000001"
    total = 0
    for turn in range(200):
        key, rid = rig.call(sid)
        n = 1 + turn % 7
        total += n
        rig.step([(rid, [9] * n, "stop")], advance=0.01)
    # Turn 201: NEL's turn counter answers 429 before d153_ledger_tag runs,
    # so no key, no tag line, no request reaches vLLM.
    acc = rig.account()
    assert len([k for k in acc.keys if k.startswith(sid)]) == 200
    assert acc.sessions[sid] == total and acc.never_admitted == []


def test_error_finish_inside_a_step_is_consistent(rig):
    key, rid = rig.call("eeee000000000001")
    rig.step([(rid, [1, 2], None)])
    rig.abort(rid, status="FINISHED_ERROR")             # finish_requests from inside update_from_output
    rig.engines[0].live.add(rid)
    rig.step([(rid, [], "error")])                        # the error output that follows, 0 tokens
    acc = rig.account()
    assert acc.keys[key] == 2 and not acc.key_completed[key]


def test_parallel_sampling_children_sum_into_one_key(rig):
    key, a = rig.call("ffff000000000001")
    b = rig.admit("chatcmpl-" + key)
    rig.step([(a, [1, 2], "stop"), (b, [1, 2, 3], "stop")])
    assert rig.account().keys[key] == 5


def test_requests_spread_over_engines(tmp_path, monkeypatch):
    rig = Rig(tmp_path, monkeypatch, engines=4)
    keys = []
    for engine in range(4):
        key, rid = rig.call(f"{engine + 1:016x}", engine=engine)
        rig.step([(rid, [1] * (engine + 1), "stop")], engine=engine)
        keys.append(key)
    acc = rig.account()
    assert [acc.keys[k] for k in keys] == [1, 2, 3, 4] and len(acc.engines) == 4


def test_mapped_but_never_scheduled_and_untagged_probe(rig):
    key, rid = rig.call("abab000000000001")
    rig.engines[0].live.discard(rid)                      # aborted in the frontend before the core saw it
    probe = rig.admit("chatcmpl-0b1e6f0a1c2d3e4f")         # a Judge probe call without a tag key
    rig.step([(probe, [1, 2, 3], "stop")])
    acc = rig.account()
    assert acc.keys[key] == 0 and acc.never_scheduled == 1
    assert acc.untagged_requests == 1 and acc.untagged_tokens == 3
    assert rig.account(max_untagged_requests=1).untagged_requests == 1
    with pytest.raises(ledger.LedgerInfrastructure, match="without a ledger key"):
        rig.account(max_untagged_requests=0)


def test_preemption_tokens_counted_once(rig):
    # The scheduler returns each sampled token once; after a preemption the
    # recompute prefill returns no tokens, so the sum is the output length.
    # The real AsyncScheduler is driven through a preemption on the rig.
    key, rid = rig.call("acac000000000001")
    rig.step([(rid, [1, 2], None)])
    rig.step([(rid, [], None)])            # preempted, recompute prefill chunk
    rig.step([(rid, [], None)])
    rig.step([(rid, [3], "stop")])
    assert rig.account().keys[key] == 3


# ---------------------------------------------------------------- inconsistencies are Infrastructure


def _write(path, lines, tail=""):
    path.write_text("".join(json.dumps(x) + "\n" for x in lines) + tail)


def _minimal(tmp_path):
    d = tmp_path / "L"
    d.mkdir()
    _write(d / "identity.jsonl", [{"api": {"format": 1}}, {"map": "chatcmpl-ab.000001.0000000a-1", "id": "chatcmpl-ab.000001.0000000a"}])
    _write(d / "engine-0-1.jsonl", [{"engine": {"format": 1}}, {"id": "chatcmpl-ab.000001.0000000a-1", "tokens": 2, "finished": True, "reason": "stop"}])
    tags = tmp_path / "tags.jsonl"
    _write(tags, [{"sid": "ab", "key": "ab.000001.0000000a", "t": 1.0}])
    return d, tags


def _account(d, tags):
    identity, engines = ledger.ledger_files(d)
    return ledger.account(engines, identity, {"swe": [tags]})


def test_minimal_ledger_reads(tmp_path):
    d, tags = _minimal(tmp_path)
    assert _account(d, tags).sessions == {"ab": 2}
    assert ledger.finalize([d / "engine-0-1.jsonl"], [d / "identity.jsonl"], tags) == {"ab": 2}
    assert ledger.finalize([d / "engine-0-1.jsonl"], [d / "identity.jsonl"], [tags]) == {"ab": 2}


@pytest.mark.parametrize("case", [
    "partial", "unmapped", "after_finish", "unfinished", "dup_key", "missing_tag", "sid_mismatch",
    "stray_file", "two_engines", "identity_conflict", "bad_delta", "negative", "bad_reason", "bad_key", "no_time",
])
def test_inconsistent_ledgers_are_infrastructure(tmp_path, case):
    d, tags = _minimal(tmp_path)
    eng = d / "engine-0-1.jsonl"
    rid = "chatcmpl-ab.000001.0000000a-1"
    if case == "partial":
        eng.write_text(eng.read_text() + '{"id": "x", "tok')
    elif case == "unmapped":
        _write(eng, [{"id": "chatcmpl-zz-1", "tokens": 1, "finished": True}])
    elif case == "after_finish":
        eng.write_text(eng.read_text() + json.dumps({"id": rid, "tokens": 1, "finished": False}) + "\n")
    elif case == "unfinished":
        _write(eng, [{"id": rid, "tokens": 5, "finished": False}])
    elif case == "dup_key":
        tags.write_text(tags.read_text() * 2)
    elif case == "missing_tag":
        tags.unlink()
    elif case == "sid_mismatch":
        _write(tags, [{"sid": "cd", "key": "ab.000001.0000000a", "t": 1.0}])
    elif case == "stray_file":
        (d / "notes.txt").write_text("x")
    elif case == "two_engines":
        _write(d / "engine-1-2.jsonl", [{"id": rid, "tokens": 0, "finished": True, "cancelled": True}])
    elif case == "identity_conflict":
        (d / "identity.jsonl").write_text((d / "identity.jsonl").read_text() + json.dumps({"map": rid, "id": "chatcmpl-other"}) + "\n")
    elif case == "bad_delta":
        _write(eng, [{"id": rid, "tokens": 1, "finished": False, "extra": 1}])
    elif case == "negative":
        _write(eng, [{"id": rid, "tokens": -1, "finished": True}])
    elif case == "bad_reason":
        _write(eng, [{"id": rid, "tokens": 1, "finished": True, "reason": "bogus"}])
    elif case == "bad_key":
        _write(tags, [{"sid": "ab", "key": "ab.1.0000000a", "t": 1.0}])
    elif case == "no_time":
        _write(tags, [{"sid": "ab", "key": "ab.000001.0000000a"}])
    with pytest.raises(ledger.LedgerInfrastructure):
        _account(d, tags)


# ---------------------------------------------------------------- settling (4.5 item 1)


class FakeTime:
    def __init__(self):
        self.now = 0.0

    def clock(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


METRICS_IDLE = 'vllm:num_requests_running{engine="0"} 0.0\nvllm:num_requests_waiting{engine="0"} 0.0\n'
METRICS_BUSY = 'vllm:num_requests_running{engine="0"} 1.0\nvllm:num_requests_waiting{engine="0"} 0.0\n'


def test_settle_returns_after_quiet_period(tmp_path):
    d, _ = _minimal(tmp_path)
    t = FakeTime()
    result = ledger.settle(d, "http://x/metrics", clock=t.clock, sleep=t.sleep, fetch=lambda url: METRICS_IDLE)
    assert 5.0 <= result["seconds"] <= 6.0


def test_settle_waits_for_busy_engine_then_bound_is_infrastructure(tmp_path):
    d, _ = _minimal(tmp_path)
    t = FakeTime()
    with pytest.raises(ledger.LedgerInfrastructure, match="engine busy"):
        ledger.settle(d, "u", clock=t.clock, sleep=t.sleep, fetch=lambda url: METRICS_BUSY)
    assert 120.0 <= t.now <= 121.0


def test_settle_changing_files_is_infrastructure(tmp_path):
    d, _ = _minimal(tmp_path)
    t = FakeTime()
    eng = d / "engine-0-1.jsonl"

    def fetch(url):
        with open(eng, "a") as stream:
            stream.write(json.dumps({"id": "y", "tokens": 0, "finished": True, "cancelled": True}) + "\n")
        return METRICS_IDLE

    with pytest.raises(ledger.LedgerInfrastructure, match="still changing"):
        ledger.settle(d, "u", clock=t.clock, sleep=t.sleep, fetch=fetch)


@pytest.mark.parametrize("fetch,match", [
    (lambda url: (_ for _ in ()).throw(OSError("refused")), "unreadable"),
    (lambda url: (_ for _ in ()).throw(http.client.IncompleteRead(b"")), "unreadable"),
    (lambda url: "vllm:num_requests_running 0\n", "missing"),
])
def test_settle_unreadable_metrics_is_infrastructure(tmp_path, fetch, match):
    d, _ = _minimal(tmp_path)
    t = FakeTime()
    with pytest.raises(ledger.LedgerInfrastructure, match=match):
        ledger.settle(d, "u", clock=t.clock, sleep=t.sleep, fetch=fetch)


def test_settle_then_busy_then_idle(tmp_path):
    d, _ = _minimal(tmp_path)
    t = FakeTime()
    replies = iter([METRICS_BUSY] * 10)
    result = ledger.settle(d, "u", clock=t.clock, sleep=t.sleep, fetch=lambda url: next(replies, METRICS_IDLE))
    assert result["seconds"] >= 5.0 and result["polls"] > 10


def test_close_round_settles_and_accounts(tmp_path):
    d, tags = _minimal(tmp_path)
    t = FakeTime()
    acc = ledger.close_round(d, "u", {"swe": [tags]}, clock=t.clock, sleep=t.sleep, fetch=lambda url: METRICS_IDLE)
    assert acc.sessions == {"ab": 2}


# ---------------------------------------------------------------- trials (4.5 item 4, 8.2 item 3)


def _acc(sessions, benchmark):
    return ledger.Accounting(keys={}, sessions=sessions, session_benchmark=benchmark, key_completed={},
                             never_admitted=[], never_scheduled=0, untagged_tokens=0, untagged_requests=0,
                             unmapped_zero=0, total_tokens=sum(sessions.values()), cancelled_requests=0,
                             finish_reasons={}, engines=[])


def test_trial_tokens_follow_the_retry_rule():
    acc = _acc({"s1": 100, "s2": 40, "r1": 7, "r2": 11, "t1": 300},
               {"s1": "swe", "s2": "swe", "r1": "swe", "r2": "swe", "t1": "tb"})
    finals = [ledger.FinalTrial("swe", "django__django-1", 0, "s1"),
              ledger.FinalTrial("swe", "django__django-2", 0, "s2"),
              ledger.FinalTrial("swe", "django__django-3", 0, "s3"),     # no model call reached the tag
              ledger.FinalTrial("tb", "regex-log", 0, "t1")]
    faults = ledger.faulted_sessions([{"session": "r2", "kind": "exec_lost"}, {"sandbox": "x", "kind": "exec"},
                                      {"session": "s1", "kind": "exec"}])
    assert faults.sessions == {"r2", "s1"} and faults.unattributed == 1 and faults.direct == 2
    faulted = faults.sessions
    tt = ledger.trial_tokens(acc, finals, faulted)
    assert tt.per_trial[("swe", "django__django-1", 0)] == 100       # a final session counts even if faulted
    assert tt.per_trial[("swe", "django__django-3", 0)] == 0
    assert tt.extra == {"swe": 7} and tt.excluded == {"swe": 11}
    assert tt.retried_sessions == 2 and tt.excluded_sessions == 1
    assert tt.total("swe") == 147 and tt.trials("swe") == 3 and tt.mean("swe") == 49.0
    assert tt.mean("tb") == 300.0


def test_faults_are_attributed_by_task_and_time_only_when_unique():
    attempts = [
        {"task": "t-a", "session": "a1", "outcome": "raised:SandboxInfraError", "t0": 100.0, "t1": 200.0},
        {"task": "t-a", "session": "a2", "outcome": "graceful", "t0": 210.0, "t1": 900.0},
        {"task": "t-b", "session": "b1", "outcome": "graceful", "t0": 100.0, "t1": 300.0},
        {"task": "t-b", "session": "b2", "outcome": "graceful", "t0": 120.0, "t1": 280.0},
    ]
    faults = [
        {"kind": "exec_lost", "task": "t-a", "t": 150.0},             # inside a1 only
        {"kind": "start", "task": "t-a", "phase": "verify", "t": 205.0},   # a1 verify, before a2 started
        {"kind": "exec", "task": "t-a", "t": 500.0},                  # a1 window and a2: ambiguous
        {"kind": "env_not_ready", "task": "t-b", "t": 150.0},         # two concurrent repeats: ambiguous
        {"kind": "exec", "task": "t-c", "t": 150.0},                  # no attempt
        {"kind": "relay_restart", "task": "t-a", "t": 150.0},         # agent provokable: ignored
        {"kind": "output_truncated", "session": "a2"},                # agent provokable: ignored
        {"kind": "exec_lost", "session": "b2"},                       # names its session
    ]
    out = ledger.faulted_sessions(faults, attempts)
    assert out.sessions == {"a1", "b2"}
    assert (out.direct, out.matched, out.ambiguous, out.unattributed, out.ignored) == (1, 2, 2, 1, 2)
    assert ledger.faulted_sessions(faults[:1], attempts, window=0.0).sessions == {"a1"}


def test_faults_an_agent_can_provoke_or_without_a_kind_never_exclude():
    # The backend writes broker events with the broker's own kind; a command
    # killed at its timeout and a quota wait are not broker or E2B faults of
    # the attempt, under either spelling. A record without a kind is unknown.
    for kind in ("client_kill", "broker_client_kill", "quota_wait", "broker_quota_wait", "relay", "relay_closed",
                 "relay_restart", "e2big", "output_truncated", "image_release", "pending_pin", None):
        record = {"session": "s1", "task": "t-a", "t": 150.0}
        if kind is not None:
            record["kind"] = kind
        out = ledger.faulted_sessions([record], [{"task": "t-a", "session": "s1", "t0": 100.0, "t1": 200.0}])
        assert out.sessions == set() and out.ignored == 1, kind


def test_fault_phase_decides_which_attempt_can_own_it():
    # a1 was retried without any fault (for example the no progress probe);
    # the retry a2 never reached solve because its agent sandbox did not
    # start, so a2 has no H3 record. That start fault must not exclude a1.
    retried = [{"task": "t-a", "session": "a1", "t0": 100.0, "t1": 200.0}]
    for kind in ("start", "env_not_ready"):
        out = ledger.faulted_sessions([{"kind": kind, "task": "t-a", "phase": "agent", "t": 210.0}], retried)
        assert out.sessions == set() and out.unattributed == 1, kind
    # A verify sandbox exists only after solve returned: a verify fault inside
    # repeat r1's solve span belongs to r0, whose solve already ended.
    repeats = [{"task": "t-a", "session": "r0", "t0": 100.0, "t1": 200.0},
               {"task": "t-a", "session": "r1", "t0": 150.0, "t1": 400.0}]
    out = ledger.faulted_sessions([{"kind": "exec", "task": "t-a", "phase": "verify", "t": 250.0}], repeats)
    assert out.sessions == {"r0"} and out.matched == 1
    # The same time in the agent phase is ambiguous between the two repeats.
    out = ledger.faulted_sessions([{"kind": "exec", "task": "t-a", "phase": "agent", "t": 250.0}], repeats)
    assert out.sessions == set() and out.ambiguous == 1
    # A record without a usable time or task excludes nothing.
    for record in ({"kind": "exec", "task": "t-a"}, {"kind": "exec", "t": 150.0},
                   {"kind": "exec", "task": "t-a", "t": True}):
        assert ledger.faulted_sessions([record], repeats).unattributed == 1


@pytest.mark.parametrize("finals", [
    [ledger.FinalTrial("swe", "a", 0, None)],
    [ledger.FinalTrial("swe", "a", 0, "s1"), ledger.FinalTrial("swe", "b", 0, "s1")],
    [ledger.FinalTrial("swe", "a", 0, "s1"), ledger.FinalTrial("swe", "a", 0, "s2")],
    [ledger.FinalTrial("tb", "a", 0, "s1")],
])
def test_trial_tokens_reject_inconsistent_finals(finals):
    with pytest.raises(ledger.LedgerInfrastructure):
        ledger.trial_tokens(_acc({"s1": 1, "s2": 2}, {"s1": "swe", "s2": "swe"}), finals, set())


# ---------------------------------------------------------------- usage cross check (4.5 item 6)


def test_usage_cross_check(rig):
    sid = "0123456789abcdef"
    rows = []
    for n in (3, 5, 5, 8):
        key, rid = rig.call(sid)
        rig.step([(rid, [1] * n, "stop")])
        rows.append({"session_id": sid, "status_code": 200, "usage": {"completion_tokens": n}})
    key, rid = rig.call(sid)
    rig.step([(rid, [1, 1], None)])
    rig.abort(rid)                                        # cancelled: no 200 row, not compared
    rows.append({"session_id": sid, "status_code": 429, "usage": {}})
    acc = rig.account()
    assert ledger.usage_cross_check(acc, rows) == {"calls": 4, "matched": 4, "mismatched": 0, "usage_rows": 4,
                                                   "flag": False}
    rows[1]["usage"]["completion_tokens"] = 6
    report = ledger.usage_cross_check(acc, rows)
    assert report["mismatched"] == 1 and report["flag"] is True


def test_error_finish_is_not_a_completed_call(rig):
    # vLLM answers a finish reason "error" with a 500, so there is no usage
    # row to compare; the call keeps its tokens but leaves the cross check.
    sid = "0123456789abcdee"
    ok, a = rig.call(sid)
    rig.step([(a, [1, 1, 1], "stop")])
    bad, b = rig.call(sid)
    rig.step([(b, [1, 1], "error")])
    acc = rig.account()
    assert acc.key_completed[ok] and not acc.key_completed[bad] and acc.sessions[sid] == 5
    rows = [{"session_id": sid, "status_code": 200, "usage": {"completion_tokens": 3}},
            {"session_id": sid, "status_code": 500, "usage": {}}]
    assert ledger.usage_cross_check(acc, rows)["calls"] == 1 and not ledger.usage_cross_check(acc, rows)["flag"]


def test_ledger_cli_summary(rig, capsys):
    key, rid = rig.call("1111000000000001")
    rig.step([(rid, [1, 2], "stop")])
    assert ledger.main(["--ledger-dir", str(rig.dir), "--tag-log", f"swe={rig.tags['swe']}",
                        "--tag-log", f"tb={rig.tags['tb']}"]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["tokens"] == 2 and summary["keys"] == 1


# ---------------------------------------------------------------- wording


def test_no_dash_punctuation_in_prose():
    for path in OWN_FILES:
        tokens = tokenize.generate_tokens(io.StringIO(path.read_text()).readline)
        for tok in tokens:
            if tok.type == tokenize.COMMENT or (tok.type == tokenize.STRING and len(tok.string) > 60):
                text = tok.string
                assert "\u2014" not in text and "\u2013" not in text, (path.name, tok.start)
                assert " - " not in text and " -- " not in text, (path.name, tok.start)


# ---------------------------------------------------------------- on the rig: the pinned vLLM 0.26.0 wheel

needs_vllm = pytest.mark.skipif(not VLLM_PY, reason="set D153_VLLM026_PYTHON to a CPU venv with vllm==0.26.0")


@needs_vllm
@pytest.mark.parametrize("offline", [False, True], ids=["online", "hub_offline"])
def test_vllm026_hook_points(offline):
    """Both without and with HF_HUB_OFFLINE=1 (serve_env sets it for the
    Judge's server): the offline run resolves the model and tokenizer names
    through the stand in, and every check passes either way."""
    env = {k: v for k, v in os.environ.items() if k not in ("HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE")}
    env["CUDA_VISIBLE_DEVICES"] = ""
    if offline:
        env.update(HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1")
    result = subprocess.run([VLLM_PY, "-I", str(TESTS / "serve.py"), "--check-hooks"], capture_output=True,
                            text=True, timeout=900, env=env)
    lines = [x for x in result.stdout.splitlines() if x.startswith(serve.REPORT_MARKER)]
    assert len(lines) == 1, result.stderr[-2000:]
    report = json.loads(lines[0][len(serve.REPORT_MARKER):])
    failed = {k: v for k, v in report["checks"].items() if not v["ok"]}
    assert report["vllm"] == "0.26.0" and not failed and result.returncode == 0, failed
    parse = report["checks"]["vllm serve parse equals reference except exceptions"]["value"]
    assert parse["hub_offline"] is offline
    assert parse["offline_resolution"] == ([serve.SERVED_NAME, "/opt/d153/candidate-check", serve.BASE_TOKENIZER]
                                           if offline else [])


# Run with the vLLM 0.26.0 interpreter: drives the real AsyncScheduler through
# CountingScheduler with a tiny local config (no weights, no executor, no
# engine), forcing preemptions, a client abort with the next step in flight
# and a never admitted key, then reads the ledger with ledger.account.
SIM_SCRIPT = r'''"""Drive the real vLLM 0.26.0 AsyncScheduler through accounting.CountingScheduler.

Pure scheduler bookkeeping: no executor, no engine, no model weights, no GPU.
argv: <tests dir> <work dir>; prints one line "D153_SIM <json>".
"""
import collections
import json
import os
import random
import sys

tests_dir, work = sys.argv[1], sys.argv[2]
sys.dont_write_bytecode = True  # -I ignores PYTHONDONTWRITEBYTECODE; tests/ must stay free of bytecode
sys.path.insert(0, tests_dir)
os.makedirs(work, exist_ok=True)

from vllm import platforms  # noqa: E402

if not platforms.current_platform.device_type:
    from vllm.platforms.cpu import CpuPlatform

    platforms.current_platform = CpuPlatform()

import torch  # noqa: E402
from vllm.config import CacheConfig, DeviceConfig, ModelConfig, SchedulerConfig, VllmConfig  # noqa: E402
from vllm.sampling_params import SamplingParams  # noqa: E402
from vllm.utils.import_utils import resolve_obj_by_qualname  # noqa: E402
from vllm.v1.core.sched.async_scheduler import AsyncScheduler  # noqa: E402
from vllm.v1.kv_cache_interface import FullAttentionSpec, KVCacheConfig, KVCacheGroupSpec  # noqa: E402
from vllm.v1.outputs import ModelRunnerOutput  # noqa: E402
from vllm.v1.request import Request, RequestStatus  # noqa: E402
from vllm.v1.structured_output import StructuredOutputManager  # noqa: E402

import accounting  # noqa: E402
import ledger  # noqa: E402
import serve  # noqa: E402

model_dir = os.path.join(work, "tiny")
os.makedirs(model_dir, exist_ok=True)
with open(os.path.join(model_dir, "config.json"), "w") as f:
    json.dump({"architectures": ["LlamaForCausalLM"], "model_type": "llama", "hidden_size": 64,
               "intermediate_size": 128, "num_attention_heads": 4, "num_hidden_layers": 1,
               "num_key_value_heads": 4, "vocab_size": 1000, "max_position_embeddings": 4096,
               "torch_dtype": "float16", "eos_token_id": 2, "bos_token_id": 1}, f)

BLOCK = 16
NUM_BLOCKS = 24
SPECS = [(90, 60), (90, 60), (90, 60), (60, 40), (40, 30)]


def scenario(name, overlap, flush_seconds):
    ledger_dir = os.path.join(work, name, "ledger")
    os.makedirs(ledger_dir)
    os.environ["LIGHTNING_TOKEN_LEDGER"] = ledger_dir
    accounting.FLUSH_SECONDS = flush_seconds
    model_config = ModelConfig(model=model_dir, skip_tokenizer_init=True, dtype="float16", seed=42,
                               max_model_len=1024)
    scheduler_config = SchedulerConfig(max_num_seqs=8, max_num_batched_tokens=128, max_model_len=1024,
                                       enable_chunked_prefill=True, is_encoder_decoder=False,
                                       async_scheduling=True, scheduler_cls="accounting.CountingScheduler")
    cache_config = CacheConfig(block_size=BLOCK, gpu_memory_utilization=0.9, cache_dtype="auto",
                               enable_prefix_caching=False)
    vllm_config = VllmConfig(model_config=model_config, scheduler_config=scheduler_config,
                             cache_config=cache_config, device_config=DeviceConfig("cpu"))
    resolved = vllm_config.scheduler_config.async_scheduling
    # On a GPU host with the mp or Ray V2 executor the stock resolution is
    # true (vllm/config/vllm.py); the CPU stand in platform resolves false.
    vllm_config.scheduler_config.async_scheduling = True
    cache_config.num_gpu_blocks = NUM_BLOCKS
    kv_cache_config = KVCacheConfig(num_blocks=NUM_BLOCKS, kv_cache_tensors=[], kv_cache_groups=[
        KVCacheGroupSpec(["layer0"], FullAttentionSpec(block_size=BLOCK, num_kv_heads=1, head_size=1,
                                                        dtype=torch.float32))])
    cls = vllm_config.scheduler_config.get_scheduler_cls()
    assert cls is resolve_obj_by_qualname("accounting.CountingScheduler") and issubclass(cls, AsyncScheduler)
    scheduler = cls(vllm_config=vllm_config, kv_cache_config=kv_cache_config,
                    structured_output_manager=StructuredOutputManager(vllm_config), block_size=BLOCK,
                    include_finished_set=False, log_stats=True)

    rng = random.Random(11)
    sid = "%016x" % rng.getrandbits(64)
    tag_log = os.path.join(work, name, "tags.jsonl")
    fd = serve.open_identity_file(ledger_dir)
    requests, keys = {}, {}
    with open(tag_log, "w") as tags:
        for i, (prompt, out) in enumerate(SPECS):
            key = f"{sid}.{i + 1:06d}.{rng.getrandbits(32):08x}"
            tags.write(json.dumps({"sid": sid, "key": key, "t": float(i)}) + "\n")
            external = "chatcmpl-" + key
            internal = f"{external}-{rng.getrandbits(32):08x}"
            keys[internal] = key
            os.write(fd, (json.dumps({"map": internal, "id": external}) + "\n").encode())
            request = Request(internal, list(range(10, 10 + prompt)), SamplingParams(max_tokens=out, ignore_eos=True),
                              None)
            requests[internal] = request
            scheduler.add_request(request)
        # One more key never admitted (a context overflow 400).
        key = f"{sid}.{len(SPECS) + 1:06d}.{rng.getrandbits(32):08x}"
        tags.write(json.dumps({"sid": sid, "key": key, "t": 99.0}) + "\n")
    os.close(fd)

    victim = list(requests)[1]
    aborted_at = None
    discarded = 0
    steps = 0
    queue = collections.deque()

    def model(so):
        ids = list(so.num_scheduled_tokens)
        sampled = []
        for rid in ids:
            request = scheduler.requests.get(rid)
            sampled.append([] if request is None or request.is_prefill_chunk else [7])
        return ModelRunnerOutput(req_ids=ids, req_id_to_index={r: i for i, r in enumerate(ids)},
                                 sampled_token_ids=sampled)

    while (scheduler.has_requests() or queue) and steps < 5000:
        steps += 1
        depth = 2 if overlap else 1
        if scheduler.has_requests() and len(queue) < depth:
            so = scheduler.schedule()
            queue.append((so, model(so)))
            if overlap and len(queue) < depth:
                continue
        so, mro = queue.popleft()
        if aborted_at is not None and victim in mro.req_id_to_index:
            discarded += len(mro.sampled_token_ids[mro.req_id_to_index[victim]])
        scheduler.update_from_output(so, mro)
        if aborted_at is None and len(requests[victim].output_token_ids) >= 25:
            # Client disconnect while (with overlap) the next step is in flight.
            scheduler.finish_requests([victim], RequestStatus.FINISHED_ABORTED)
            aborted_at = steps
    scheduler.shutdown()

    identity, engines = ledger.ledger_files(ledger_dir)
    acc = ledger.account(engines, identity, {"swe": [tag_log]})
    counted = {keys[rid]: acc.keys[keys[rid]] for rid in requests}
    outputs = {keys[rid]: len(r.output_token_ids) for rid, r in requests.items()}
    lines = sum(len(open(p).read().splitlines()) for p in engines)
    return {
        "steps": steps, "overlap": overlap, "flush_seconds": flush_seconds, "lines": lines,
        "async_resolved_on_cpu_host": resolved, "base": cls.__mro__[2].__name__,
        "preemptions": sum(r.num_preemptions for r in requests.values()),
        "preempted_requests": sum(1 for r in requests.values() if r.num_preemptions),
        "outputs": outputs, "counted": counted, "equal": counted == outputs,
        "session_tokens": acc.sessions[sid], "output_sum": sum(outputs.values()),
        "never_admitted": len(acc.never_admitted), "cancelled": acc.cancelled_requests,
        "victim_status": requests[victim].status.name, "victim_tokens": outputs[keys[victim]],
        "discarded_after_abort": discarded, "statuses": sorted({r.status.name for r in requests.values()}),
        "finish_reasons": acc.finish_reasons,
    }


result = {"sequential": scenario("sequential", overlap=False, flush_seconds=1.0),
          "overlap_per_step": scenario("overlap", overlap=True, flush_seconds=0.0)}
print("D153_SIM " + json.dumps(result, sort_keys=True))
'''


@needs_vllm
def test_vllm026_real_scheduler_counts_every_returned_token(tmp_path):
    script = tmp_path / "sim.py"
    script.write_text(SIM_SCRIPT)
    result = subprocess.run([VLLM_PY, "-I", "-B", str(script), str(TESTS), str(tmp_path / "work")], capture_output=True,
                            text=True, timeout=900, env=dict(os.environ, CUDA_VISIBLE_DEVICES=""))
    lines = [x for x in result.stdout.splitlines() if x.startswith("D153_SIM ")]
    assert result.returncode == 0 and len(lines) == 1, result.stderr[-3000:]
    report = json.loads(lines[0][len("D153_SIM "):])
    for name, run in report.items():
        assert run["base"] == "AsyncScheduler", name
        assert run["equal"] and run["session_tokens"] == run["output_sum"] == 215, name
        assert run["preempted_requests"] >= 1 and run["preemptions"] >= 1, name
        assert run["never_admitted"] == 1 and run["cancelled"] == 1, name
        assert run["victim_status"] == "FINISHED_ABORTED" and run["victim_tokens"] == 25, name
        assert run["finish_reasons"] == {"length": 4}, name
    assert report["overlap_per_step"]["discarded_after_abort"] >= 1
    assert report["overlap_per_step"]["lines"] > 100 and report["sequential"]["lines"] < 20
