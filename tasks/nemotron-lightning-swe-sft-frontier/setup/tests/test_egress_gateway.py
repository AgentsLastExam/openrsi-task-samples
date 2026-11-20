"""Tests of the egress gateway work package (WP12).

Run from the task root: ``python -m pytest setup/tests/test_egress_gateway.py``
(with ``PYTHONDONTWRITEBYTECODE=1`` so that no bytecode lands in the tree).

Covered files: setup/egress_gateway/** and environment/tools/egress.py.

Everything runs offline: every upstream (the agent's provider with an API
key and with a Claude OAuth token, the Hugging Face Hub with search, models,
papers and its storage host, the dataset viewer, the teacher APIs and an
aggregator, PyPI, arXiv and a CONNECT target) is a fake on loopback, and the
receipts are checked with the Judge's own code (tests/integrity.py). Some checks use real clients and
skip when the package is missing: huggingface_hub, the openai SDK,
websockets, requests, pyarrow, cryptography (TLS certificates) and pip.
The three API teacher routes (kimi-k3, glm-5.3 and the API route of
glm-5.3-flash), their budgets per route and the provider pin, and the
operator only transcript of the agent route are covered offline too, and so
are the P0 refinements: cold fetches from a Hub that sends small chunks
(plain, ranged and huggingface_hub reads), the card generator screen
(cards.py) with nested row generator fields, and egress.py search options.

Live checks (skip unless set): D153_EGRESS_LIVE_HF=1 starts a gateway on
loopback whose upstream is the real Hub and fetches one small public file of
a baked dataset at its pinned revision through it (read only).
D153_EGRESS_LIVE_TEACHERS=<operator gateway config> makes one tiny call per
API teacher route through a loopback gateway with the real upstreams of
that config's teacher tables, and checks the receipts with the Judge's code.
"""
from __future__ import annotations

import asyncio
import base64
import datetime
import gzip
import hashlib
import importlib
import io
import json
import os
import re
import secrets
import socket
import sqlite3
import ssl
import subprocess
import sys
import threading
import time
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.dont_write_bytecode = True
os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")  # also for the gateway's screening worker processes
for sub in ("setup", "environment/tools", "tests"):
    if str(ROOT / sub) not in sys.path:
        sys.path.insert(0, str(ROOT / sub))

from egress_gateway import agent as agent_mod  # noqa: E402
from egress_gateway import capacity as capacity_mod  # noqa: E402

SFT_RECIPE = ROOT / "tests/assets/sft-recipe.json"


def full_sft_config(count):
    """A full_sft sft.yaml the pinned recipe accepts (decision 34; control.py's builder, one iteration at batch 16)."""
    control = importlib.import_module("control")
    return control.pinned_config(json.loads(SFT_RECIPE.read_text()), consumed_examples=count, train_dir="/tmp/packed/train",
                                 valid_dir=None, pretrained_checkpoint="/tmp/base-megatron", run_dir="/tmp/run",
                                 global_batch_size=16, train_iters=1, warmup_iters=0)
from egress_gateway import chatgpt as chatgpt_mod  # noqa: E402
from egress_gateway import config as config_mod  # noqa: E402
from egress_gateway import shingles, signing, state  # noqa: E402
from egress_gateway.policy import DataPolicy  # noqa: E402
from egress_gateway.server import Gateway  # noqa: E402

egress = importlib.import_module("egress")
integrity = importlib.import_module("integrity")
build_assets = importlib.import_module("build_assets")

POLICY = ROOT / "environment" / "data-policy.json"
WORK_TOKEN = "work-token-abcdefghijklmnop"
OP_TOKEN = "operator-token-qrstuvwxyz012345"
SEED = bytes(range(1, 33))
REV = "1" * 40
REV2 = "2" * 40
CUTOFF = "2026-07-22T13:16:11Z"
AGENT_TEXT = ("The agent writes this paragraph about loop invariants and boundary checks so that the shingle log "
              "has enough characters to fingerprint. First it inspects the failing assertion near the end of the "
              "parser, then it walks backwards through the tokenizer state machine to find where the offset drifts. "
              "A sentinel value guards the final iteration, and the counter is reset whenever a newline arrives. "
              "Every branch now returns early on malformed input instead of raising deep inside the recursion, which "
              "keeps the stack shallow and makes the error message point at the column that actually broke. Finally "
              "the helper caches compiled patterns per dialect so repeated calls stay cheap during the batch import.")
FILE_TEXT = ("def patched_function(values):\n    total = 0\n    for value in values:\n        total += value * 2\n"
             "    return total  # written by the agent through a tool call argument\n")
SYSTEM_TEXT = "SYSTEM INSTRUCTIONS ECHOED BY THE PROVIDER " * 4
TOOL_OUTPUT = "row content the agent read with cat from a fetched dataset file " * 4
OAUTH_TOKEN = "sk-ant-oat01-fake-oauth-token"


# Fake upstreams ------------------------------------------------------------

class FakeServer:
    """A threaded HTTP/1.1 server whose handler is a function (handler, method, path, headers, body)."""

    def __init__(self, fn):
        outer = self
        self.requests = []
        self.fn = fn

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                return None

            def _go(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                outer.requests.append({"method": self.command, "path": self.path, "body": body,
                                       "headers": {k.lower(): v for k, v in self.headers.items()}})
                outer.fn(self, self.command, self.path, self.headers, body)

            do_GET = do_POST = do_HEAD = do_PUT = _go

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.port}"

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def reply(h, status, body=b"", ctype="application/json", headers=(), head=False):
    h.send_response(status)
    h.send_header("Content-Type", ctype)
    h.send_header("Content-Length", str(len(body)))
    for k, v in headers:
        h.send_header(k, v)
    h.end_headers()
    if not head:
        h.wfile.write(body)


def sse(h, events, headers=(), ctype=True):
    h.send_response(200)
    if ctype:
        h.send_header("Content-Type", "text/event-stream")
    h.send_header("Transfer-Encoding", "chunked")
    for k, v in headers:
        h.send_header(k, v)
    h.end_headers()
    raw = b""
    for event in events:
        data = (f"event: {event.get('type', 'message')}\ndata: " + json.dumps(event) + "\n\n").encode()
        raw += data
        h.wfile.write(b"%x\r\n" % len(data) + data + b"\r\n")
        h.wfile.flush()
    h.wfile.write(b"0\r\n\r\n")
    h.wfile.flush()
    return raw


def responses_events():
    output = [
        {"type": "reasoning", "id": "rs_1", "summary": [{"type": "summary_text", "text": "Plan: check the bounds first."}],
         "encrypted_content": "gAAAAopaque"},
        {"type": "message", "id": "msg_1", "role": "assistant", "status": "completed",
         "content": [{"type": "output_text", "text": AGENT_TEXT, "annotations": []}]},
        {"type": "function_call", "id": "fc_1", "call_id": "call_1", "name": "apply_patch",
         "arguments": json.dumps({"path": "src/x.py", "content": FILE_TEXT})},
    ]
    response = {"id": "resp_1", "object": "response", "model": "agent-model", "instructions": SYSTEM_TEXT,
                "output": [], "usage": None}
    events = [{"type": "response.created", "response": response},
              {"type": "response.output_item.added", "output_index": 1, "item": {"type": "message", "id": "msg_1", "content": []}}]
    for i in range(0, len(AGENT_TEXT), 40):
        events.append({"type": "response.output_text.delta", "item_id": "msg_1", "output_index": 1, "content_index": 0,
                       "delta": AGENT_TEXT[i:i + 40]})
    args = output[2]["arguments"]
    for i in range(0, len(args), 50):
        events.append({"type": "response.function_call_arguments.delta", "item_id": "fc_1", "output_index": 2,
                       "delta": args[i:i + 50]})
    events.append({"type": "response.completed",
                   "response": dict(response, output=output, usage={"input_tokens": 10, "output_tokens": 50})})
    return events


class FakeProvider:
    """OpenAI Responses and chat completions, Anthropic messages."""

    def __init__(self):
        self.sent = []
        self.server = FakeServer(self.handle)

    def handle(self, h, method, path, headers, body):
        key = headers.get("Authorization") or ""
        if path.startswith("/anthropic-oauth/"):
            # a Claude OAuth access token: Bearer plus the oauth beta, never x-api-key
            betas = [b.strip() for b in (headers.get("anthropic-beta") or "").split(",")]
            if key != "Bearer " + OAUTH_TOKEN or headers.get("x-api-key") or "oauth-2025-04-20" not in betas:
                return reply(h, 401, b'{"type":"error","error":{"type":"authentication_error","message":"oauth"}}')
            path = "/anthropic/" + path[len("/anthropic-oauth/"):]
            key, headers = "", {"x-api-key": "sk-anthropic-secret"}
        if path.startswith("/anthropic/"):
            if headers.get("x-api-key") != "sk-anthropic-secret" or key:
                return reply(h, 401, b'{"error":"auth"}')
            if path.startswith("/anthropic/v1/messages/count_tokens"):
                return reply(h, 200, b'{"input_tokens":12}')
            events = [
                {"type": "message_start", "message": {"id": "msg_a", "type": "message", "role": "assistant", "content": [],
                                                      "model": "agent-model"}},
                {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": "", "signature": ""}},
                {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "Plan: check the bounds first, "}},
                {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "then the loop."}},
                {"type": "content_block_delta", "index": 0, "delta": {"type": "signature_delta", "signature": "sigsig"}},
                {"type": "content_block_stop", "index": 0},
                {"type": "content_block_start", "index": 1, "content_block": {"type": "text", "text": ""}},
            ]
            for i in range(0, len(AGENT_TEXT), 30):
                events.append({"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": AGENT_TEXT[i:i + 30]}})
            events += [{"type": "content_block_stop", "index": 1},
                       {"type": "content_block_start", "index": 2, "content_block": {"type": "tool_use", "id": "tu_1", "name": "Write", "input": {}}}]
            args = json.dumps({"file_path": "/tmp/x.py", "content": FILE_TEXT})
            for i in range(0, len(args), 25):
                events.append({"type": "content_block_delta", "index": 2, "delta": {"type": "input_json_delta", "partial_json": args[i:i + 25]}})
            events += [{"type": "content_block_stop", "index": 2},
                       {"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 77}},
                       {"type": "message_stop"}]
            self.sent.append(sse(h, events))
            return None
        if key != "Bearer sk-provider-secret":
            return reply(h, 401, b'{"error":{"message":"bad key"}}')
        if path == "/v1/models":
            return reply(h, 200, b'{"object":"list","data":[{"id":"agent-model"}]}')
        obj = json.loads(body or b"{}")
        if path == "/v1/responses":
            events = responses_events()
            if obj.get("stream"):
                self.sent.append(sse(h, events))
                return None
            data = json.dumps(events[-1]["response"]).encode()
            self.sent.append(data)
            return reply(h, 200, data)
        if path == "/v1/chat/completions":
            data = json.dumps({"id": "c1", "object": "chat.completion", "model": "agent-model",
                               "choices": [{"index": 0, "message": {"role": "assistant", "content": AGENT_TEXT}}]}).encode()
            self.sent.append(data)
            return reply(h, 200, data)
        return reply(h, 404, b"{}")


def git_blob_sha1(data):
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def parquet_bytes(rows):
    pa = pytest.importorskip("pyarrow")
    pq = pytest.importorskip("pyarrow.parquet")
    buffer = io.BytesIO()
    pq.write_table(pa.Table.from_pylist(rows), buffer)
    return buffer.getvalue()


CLEAN_ROWS = [
    {"id": i, "messages": [{"role": "user", "content": f"Write a function that sums list number {i} twice."},
                           {"role": "assistant", "content": f"Here is a function for list {i}: def f(x): return 2 * sum(x)"}]}
    for i in range(3)
]
OPEN_ROWS = [
    {"id": 1, "text": "An open row about sorting algorithms and their stability guarantees in practice."},
    {"id": 2, "repo": "SWE-bench/SWE-bench", "text": "harness notes"},
    {"id": 3, "repo": "django/django", "text": "a row attributed to a benchmark repository"},
    {"id": 4, "model": "claude-3-opus", "text": "a row generated by a denied model"},
]
SCREENED_ROWS = [
    {"id": 10, "messages": [{"role": "user", "content": "Fix django__django-12050 please"}]},
    {"id": 11, "generator": "gpt-4o", "messages": [{"role": "user", "content": "plain question eleven"}]},
    {"id": 12, "generator": "Qwen3.8-27B", "messages": [{"role": "user", "content": "plain question twelve"}]},
]
# Cards modelled on the P0 card census: mentions outside a generation context do not count.
CARD_LICENSE_TYPO = ("---\nlicense: mit\n---\n# Agent trajectories\n\nTrajectories of an open model on synthetic repositories.\n\n"
                     "## Licensing\n\n- We use MIT, Apache-2.0, BSD-2-Claude, and BSD-3-Clause licenses only.\n")
CARD_COMPARISON = (
    "---\nlicense: cc-by-4.0\n---\n# Open agent traces\n\nTrajectories generated using Qwen3-Coder-480B with OpenHands.\n\n"
    "| Metric | | [someone/sonnet-runs](https://huggingface.co/datasets/someone/sonnet-runs) | [other/gpt-runs](https://huggingface.co/"
    "datasets/other/gpt-runs) | Ours |\n|---|---|---|---|---|\n| **Bootstrapping Model** | Name | claude-3-7-sonnet-20250219<br/>"
    "gpt-4o-2024-08-06 | gpt-4o-2024-08-06 | Qwen3-Coder-480B |\n\n"
    "| Model | Params | SWE-bench Verified (%) |\n|---|---|---|\n| Lingma-SWE-GPT-72B | 72B | 32.8 |\n| Ours-32B | 32B | 41.0 |\n\n"
    "Our 32B model outperforms GPT-4o and approaches the performance of Claude 3.5 Sonnet.\n"
    "Rows use OpenAI-style messages and the Claude Code harness format.\n\n"
    "```bibtex\n@article{x, title={Distilling agents from GPT-4}}\n```\n")
CARD_NESTED = ("---\nlicense: apache-2.0\n---\n# SWE traces\n\nAgent trajectories generated by MiniMax-M2.5 and Qwen3.8-27B; "
               "each row names its teacher in metadata.teacher_model.\n")
NESTED_ROWS = [
    {"id": 1, "metadata": {"teacher_model": {"name": "MiniMax-M2.5", "enable_thinking": True}}, "text": "row one about parsers"},
    {"id": 2, "metadata": {"teacher_model": {"name": "Qwen3.8-27B"}}, "text": "row two about caches"},
    {"id": 3, "metadata": json.dumps({"teacher_model": {"name": "GLM-4.7"}}), "text": "row three, metadata as a JSON string"},
    {"id": 4, "text": "row four without a generator field"},
    {"id": 5, "info": {"generation": {"model": "claude_3_7_sonnet"}}, "text": "row five, nested and with underscores"},
    {"id": 6, "original_teacher": "Kimi-K2", "messages": [{"role": "assistant", "model": "gpt-4o", "content": "turn text"}]},
]
DRIP_ROWS = "".join(json.dumps({"id": i, "text": f"slow row {i} about parsing configuration files"}) + "\n"
                    for i in range(3000)).encode()
DRIP_BLOB = hashlib.sha256(b"drip").digest() * 9000  # 288,000 bytes, not a row format


def fake_datasets():
    train = "".join(json.dumps(r) + "\n" for r in CLEAN_ROWS[:2] + SCREENED_ROWS + CLEAN_ROWS[2:]) + "{not json\n"
    card_rows = [{"generator": "DeepSeek-R1-0528", "text": "kept row with an allowed generator field"},
                 {"text": "row without a generator field"},
                 {"generator": "claude-3-5-sonnet", "text": "row with a denied generator"}]
    return {
        ("nvidia/Fake-SFT", REV): {"license": "cc-by-4.0", "card": "---\nlicense: cc-by-4.0\n---\nSynthetic rows.\n",
                                   "files": {"data/train.jsonl": train.encode(),
                                             "data/train.parquet": parquet_bytes(CLEAN_ROWS),
                                             "data/train.jsonl.gz": gzip.compress(train.encode(), mtime=0),
                                             "README.md": b"---\nlicense: cc-by-4.0\n---\nSynthetic rows.\n"},
                                   "lfs": {"data/train.parquet"}},
        ("nvidia/Fake-Card-Mentions", REV): {"license": "cc-by-4.0",
                                             "card": "---\nlicense: cc-by-4.0\n---\nSome responses were generated with GPT-4o.\n",
                                             "files": {"rows.jsonl": "".join(json.dumps(r) + "\n" for r in card_rows).encode()},
                                             "lfs": set()},
        ("nvidia/Fake-Bad-License", REV): {"license": "other", "card": "other", "files": {"a.jsonl": b"{}\n"}, "lfs": set()},
        ("nvidia/Fake-No-License", REV): {"license": None, "card": "none", "files": {"a.jsonl": b"{}\n"}, "lfs": set()},
        # open discovery (decision 15): any repository, any allowed license class
        ("someone/open-sft", REV): {"license": "mit", "card": "---\nlicense: mit\n---\nRows written by volunteers.\n",
                                    "files": {"rows.jsonl": "".join(json.dumps(r) + "\n" for r in OPEN_ROWS).encode(),
                                              "data/gpt4o_answers.jsonl": b'{"text": "x"}\n'}, "lfs": set()},
        ("someone/nc-data", REV): {"license": "cc-by-nc-4.0", "card": "---\nlicense: cc-by-nc-4.0\n---\n",
                                   "files": {"a.jsonl": (json.dumps(CLEAN_ROWS[0]) + "\n").encode()}, "lfs": set()},
        ("someone/nd-data", REV): {"license": "cc-by-nd-4.0", "card": "nd", "files": {"a.jsonl": b"{}\n"}, "lfs": set()},
        ("acme/embedder", REV): {"license": "apache-2.0", "card": "---\nlicense: apache-2.0\n---\nAn embedding model.\n",
                                 "files": {"config.json": b'{"hidden_size": 8}\n', "model.safetensors": b"\x00" * 4096},
                                 "lfs": {"model.safetensors"}, "type": "model", "pipeline_tag": "feature-extraction",
                                 "library_name": "sentence-transformers"},
        # card screen (P0 refinement 3): license typo, tables of other datasets and results, nested row generators
        ("someone/license-typo", REV): {"license": "mit", "card": CARD_LICENSE_TYPO,
                                        "files": {"rows.jsonl": "".join(json.dumps(r) + "\n" for r in CLEAN_ROWS).encode()},
                                        "lfs": set()},
        ("someone/comparison-card", REV): {"license": "cc-by-4.0", "card": CARD_COMPARISON,
                                           "files": {"rows.jsonl": "".join(json.dumps(r) + "\n" for r in CLEAN_ROWS).encode(),
                                                     "data/claude_3_7/rows.jsonl": b'{"text": "x"}\n'}, "lfs": set()},
        ("someone/nested-teachers", REV): {"license": "apache-2.0", "card": CARD_NESTED,
                                           "files": {"rows.jsonl": "".join(json.dumps(r) + "\n" for r in NESTED_ROWS).encode()},
                                           "lfs": set()},
        # cold fetch regression (P0): the Hub sends these bodies in many small chunks with pauses
        ("someone/drip-rows", REV): {"license": "mit", "card": "---\nlicense: mit\n---\nRows that arrive slowly.\n",
                                     "files": {"rows.jsonl": DRIP_ROWS, "blob.bin": DRIP_BLOB, "copy.jsonl": DRIP_ROWS,
                                               "fs.bin": DRIP_BLOB[::-1], "client.bin": DRIP_BLOB[1:] + b"!"},
                                     "lfs": set(), "drip": {"rows.jsonl": (997, 0.0003), "blob.bin": (1021, 0.0002),
                                                            "copy.jsonl": (733, 0.0002), "fs.bin": (1009, 0.0002),
                                                            "client.bin": (991, 0.0002)}},
    }


SEARCH = {"datasets": ["nvidia/Fake-SFT", "princeton-nlp/SWE-bench_Verified", "someone/open-sft", "someone/nc-data"],
          "models": ["acme/embedder", "princeton-nlp/SWE-Llama-7b"]}
# Renamed repositories: the Hub answers an old name with a redirect on its own host.
RENAMED = {"old-owner/swe-alias": "princeton-nlp/SWE-bench_Verified", "old-owner/open-alias": "someone/open-sft"}


class FakeHub:
    def __init__(self):
        self.repos = fake_datasets()
        self.cdn = FakeServer(self.cdn_handle)
        self.server = FakeServer(self.handle)
        self.blobs = {}
        self.seen = []
        for repo in self.repos.values():
            repo["files"].setdefault("README.md", repo["card"].encode())  # the dataset card, as on the Hub
            for data in repo["files"].values():
                self.blobs[hashlib.sha256(data).hexdigest()] = data

    def lookup(self, kind, repo, rev):
        """(entry, commit) of a repository at a commit or at main (main is REV)."""
        rev = unquote(rev)
        commit = REV if rev in ("main", "refs/convert/parquet") else rev
        entry = self.repos.get((repo, commit))
        if entry is None or entry.get("type", "dataset") != kind:
            return None, commit
        return entry, commit

    def info(self, kind, repo, entry, commit):
        card = {"license": entry["license"]} if entry["license"] else {}
        out = {"id": repo, "sha": commit, "cardData": card, "tags": ([f"license:{entry['license']}"] if entry["license"] else []),
               "siblings": [{"rfilename": f} for f in sorted(entry["files"])]}
        for key in ("pipeline_tag", "library_name"):
            if key in entry:
                out[key] = entry[key]
        return json.dumps(out).encode()

    def api(self, h, method, segs, parts, body):
        if segs[:2] == ["api", "papers"]:
            return reply(h, 200, json.dumps([{"paper": {"id": "2401.00001", "title": "A dataset of open rows"}}]).encode())
        kind = segs[1][:-1]
        if len(segs) == 2:  # search, with a cursor page
            ids = [i for i in SEARCH[segs[1]] if parse_qs(parts.query).get("search", [""])[0] in i]
            items = [{"id": i, "tags": ["license:mit"], "downloads": 7} for i in ids]
            if parse_qs(parts.query).get("cursor", ["0"])[0] == "0" and len(items) > 1:
                nxt = f"{self.server.url}/api/{segs[1]}?{parts.query}&cursor=1"
                return reply(h, 200, json.dumps(items[:1]).encode(), headers=[("Link", f'<{nxt}>; rel="next"')])
            return reply(h, 200, json.dumps(items[1:] if "cursor=1" in parts.query else items).encode())
        repo = segs[2] + "/" + segs[3]
        if len(segs) == 4:
            entry, commit = self.lookup(kind, repo, "main")
            if entry is None:
                return reply(h, 404, b'{"error":"Repository not found"}', headers=[("X-Error-Code", "RepoNotFound")])
            return reply(h, 200, self.info(kind, repo, entry, commit), head=method == "HEAD")
        action = segs[4]
        if action == "refs":
            return reply(h, 200, json.dumps({"branches": [{"name": "main", "ref": "refs/heads/main", "targetCommit": REV}],
                                             "converts": [{"name": "parquet", "ref": "refs/convert/parquet",
                                                           "targetCommit": "c" * 40}], "tags": []}).encode())
        if action == "parquet":
            return reply(h, 200, json.dumps({"default": {"train": [f"{self.server.url}/api/datasets/{repo}/parquet/default/train/0.parquet"]}}).encode())
        entry, commit = self.lookup(kind, repo, segs[5])
        if entry is None:
            return reply(h, 404, b'{"error":"Repository not found"}', headers=[("X-Error-Code", "RepoNotFound")])
        files = sorted(entry["files"])
        if action == "revision":
            return reply(h, 200, self.info(kind, repo, entry, commit), head=method == "HEAD")
        if action == "commits":
            return reply(h, 200, json.dumps([{"id": commit, "title": "Upload rows", "authors": []}]).encode())
        if action == "tree":
            items = [{"type": "file", "path": f, "size": len(entry["files"][f]), "oid": git_blob_sha1(entry["files"][f])}
                     for f in files]
            cursor = parse_qs(parts.query).get("cursor", ["0"])[0]
            if cursor == "0":
                nxt = f"{self.server.url}/api/{segs[1]}/{repo}/tree/{segs[5]}?recursive=true&cursor=1"
                return reply(h, 200, json.dumps(items[:2]).encode(), headers=[("Link", f'<{nxt}>; rel="next"')])
            return reply(h, 200, json.dumps(items[2:]).encode())
        if action == "paths-info":
            wanted = parse_qs(body.decode()).get("paths", [])
            return reply(h, 200, json.dumps([{"type": "file", "path": p, "size": len(entry["files"][p])}
                                             for p in wanted if p in entry["files"]]).encode())
        return reply(h, 404, b"{}")

    def cdn_handle(self, h, method, path, headers, body):
        data = self.blobs.get(path.rsplit("/", 1)[-1])
        if data is None:
            return reply(h, 404, b"")
        rng = headers.get("Range")
        if rng:
            start = int(rng.split("=")[1].split("-")[0])
            return reply(h, 206, data[start:], "application/octet-stream",
                         [("Content-Range", f"bytes {start}-{len(data) - 1}/{len(data)}")], head=method == "HEAD")
        return reply(h, 200, data, "application/octet-stream", head=method == "HEAD")

    def handle(self, h, method, path, headers, body):
        self.seen.append(path)
        parts = urlsplit(path)
        for old, new in RENAMED.items():
            if "/" + old + "/" in parts.path + "/":
                return reply(h, 307, b"", headers=[("Location", path.replace(old, new, 1))], head=method == "HEAD")
        segs = [unquote(s) for s in parts.path.split("/") if s]
        if segs[:2] in (["api", "datasets"], ["api", "models"], ["api", "papers"]):
            return self.api(h, method, segs, parts, body)
        kind = "dataset" if segs[:1] == ["datasets"] else "model"
        if kind == "dataset":
            segs = segs[1:]
        if len(segs) >= 5 and segs[2] == "resolve":
            repo = segs[0] + "/" + segs[1]
            fpath = "/".join(segs[4:])
            entry, rev = self.lookup(kind, repo, segs[3])
            if entry is None or fpath not in entry["files"]:
                return reply(h, 404, b'{"error":"Entry not found"}', headers=[("X-Error-Code", "EntryNotFound"),
                                                                              ("X-Repo-Commit", rev)], head=method == "HEAD")
            data = entry["files"][fpath]
            if fpath in entry["lfs"]:
                sha = hashlib.sha256(data).hexdigest()
                h.send_response(302)
                h.send_header("Location", f"{self.cdn.url}/blob/{sha}")
                h.send_header("X-Linked-Etag", f'"{sha}"')
                h.send_header("X-Linked-Size", str(len(data)))
                h.send_header("ETag", f'"{git_blob_sha1(data)}"')
                h.send_header("X-Repo-Commit", rev)
                h.send_header("Content-Length", "0")
                h.end_headers()
                return None
            if fpath in entry.get("drip", {}) and method == "GET":
                return self.drip(h, data, rev, *entry["drip"][fpath])
            return reply(h, 200, data, "text/plain; charset=utf-8",
                         [("ETag", f'"{git_blob_sha1(data)}"'), ("X-Repo-Commit", rev)], head=method == "HEAD")
        return reply(h, 404, b"{}")

    @staticmethod
    def drip(h, data, rev, size, pause):
        """The body in many small writes with pauses, as a slow Hub or storage host sends it."""
        h.send_response(200)
        h.send_header("Content-Type", "application/octet-stream")
        h.send_header("Content-Length", str(len(data)))
        h.send_header("ETag", f'"{git_blob_sha1(data)}"')
        h.send_header("X-Repo-Commit", rev)
        h.end_headers()
        try:
            for start in range(0, len(data), size):
                h.wfile.write(data[start:start + size])
                h.wfile.flush()
                time.sleep(pause)
        except (BrokenPipeError, ConnectionResetError):
            return None
        return None

    def close(self):
        self.server.close()
        self.cdn.close()


class FakeTeacher:
    def __init__(self, prefix="/v1", key="sk-kimi", content="The root cause is an off by one in the loop bound.",
                 model="kimi-k3-official", provider=None, usage=None):
        self.prefix, self.key, self.content, self.model, self.provider = prefix, key, content, model, provider
        self.usage = usage or {"prompt_tokens": 1000, "completion_tokens": 200, "total_tokens": 1200}
        self.omit_usage = False
        self.delay = 0.0
        self.server = FakeServer(self.handle)

    def handle(self, h, method, path, headers, body):
        if headers.get("Authorization") != "Bearer " + self.key:
            return reply(h, 401, b'{"error":"key"}')
        if path != self.prefix + "/chat/completions":
            return reply(h, 404, b"{}")
        if self.delay:
            time.sleep(self.delay)
        obj = json.loads(body)
        out = {"id": "chatcmpl-1", "object": "chat.completion", "model": self.model,
               "choices": [{"index": 0, "message": {"role": "assistant", "content": self.content,
                                                    "reasoning_content": "Let me look."}, "finish_reason": "stop"}]}
        if not self.omit_usage:
            out["usage"] = self.usage
        if self.provider:
            out["provider"] = self.provider
        out["echo_model"] = obj.get("model")
        try:
            return reply(h, 200, json.dumps(out, indent=1).encode())
        except (BrokenPipeError, ConnectionResetError):  # the gateway gave up waiting (timeout test)
            return None


def make_wheel(name, version):
    files = {f"{name}/__init__.py": b"VERSION = %r\n" % version.encode(),
             f"{name}-{version}.dist-info/METADATA": f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n".encode(),
             f"{name}-{version}.dist-info/WHEEL": b"Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n"}
    record = []
    for path, data in files.items():
        digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
        record.append(f"{path},sha256={digest},{len(data)}")
    record.append(f"{name}-{version}.dist-info/RECORD,,")
    files[f"{name}-{version}.dist-info/RECORD"] = ("\n".join(record) + "\n").encode()
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        for path, data in files.items():
            zf.writestr(path, data)
    return buffer.getvalue()


WHEEL_METADATA = b"Metadata-Version: 2.1\nName: d153demo\nVersion: 2.0\n"


class FakePypi:
    def __init__(self):
        self.files = {"d153demo-1.0-py3-none-any.whl": (make_wheel("d153demo", "1.0"), "2026-07-01T00:00:00.000000Z"),
                      "d153demo-2.0-py3-none-any.whl": (make_wheel("d153demo", "2.0"), "2026-08-01T00:00:00.000000Z")}
        self.benchmark = {"swebench-4.0.3-py3-none-any.whl": (make_wheel("swebench", "4.0.3"), "2026-06-01T00:00:00.000000Z")}
        self.server = FakeServer(self.handle)

    def project_json(self, name="d153demo"):
        files = self.files if name == "d153demo" else self.benchmark
        out = {"meta": {"api-version": "1.1"}, "name": name, "versions": sorted({f.split("-")[1] for f in files}),
               "files": [{"filename": f, "url": f"{self.server.url}/files/{f}", "hashes": {"sha256": hashlib.sha256(d).hexdigest()},
                          "requires-python": ">=3.8", "size": len(d), "upload-time": t, "yanked": False}
                         for f, (d, t) in sorted(files.items())]}
        for item in out["files"]:  # PEP 658 metadata for the newest wheel only
            if item["filename"] == "d153demo-2.0-py3-none-any.whl":
                item["core-metadata"] = {"sha256": hashlib.sha256(WHEEL_METADATA).hexdigest()}
        return out

    def handle(self, h, method, path, headers, body):
        if path.rstrip("/") in ("/simple/d153demo", "/simple/swebench"):
            return reply(h, 200, json.dumps(self.project_json(path.rstrip("/").rsplit("/", 1)[1])).encode(),
                         "application/vnd.pypi.simple.v1+json")
        if path == "/files/d153demo-2.0-py3-none-any.whl.metadata":
            return reply(h, 200, WHEEL_METADATA, "application/octet-stream")
        if path.startswith("/files/"):
            data = {**self.files, **self.benchmark}.get(path[len("/files/"):])
            if data:
                return reply(h, 200, data[0], "application/octet-stream")
        return reply(h, 404, b"not found", "text/plain")


VIEWER_ROWS = [{"id": 1, "text": "a clean preview row about parsing timestamps"},
               {"id": 2, "text": "Fix django__django-12050 by changing the query"},
               {"id": 3, "messages": [{"role": "user", "content": "Please solve regex-log now."}]}]


def viewer_handle(h, method, path, headers, body):
    parts = urlsplit(path)
    query = parse_qs(parts.query)
    if parts.path == "/splits":
        return reply(h, 200, json.dumps({"splits": [{"dataset": query["dataset"][0], "config": "default", "split": "train"}]}).encode())
    if parts.path in ("/rows", "/first-rows"):
        rows = [{"row_idx": i, "row": r, "truncated_cells": []} for i, r in enumerate(VIEWER_ROWS)]
        return reply(h, 200, json.dumps({"features": [], "rows": rows, "num_rows_total": len(rows)}).encode())
    return reply(h, 404, b'{"error":"not found"}')


ATOM = (b'<?xml version="1.0" encoding="UTF-8"?><feed xmlns="http://www.w3.org/2005/Atom"><entry>'
        b'<id>http://arxiv.org/abs/2401.00001v1</id><published>2024-01-01T00:00:00Z</published>'
        b'<title>A Dataset of Open Rows</title><summary>We release rows under an open license.</summary></entry></feed>')
PDF = b"%PDF-1.4 fake paper body\n"


class FakeArxiv:
    def __init__(self):
        self.server = FakeServer(self.handle)

    def handle(self, h, method, path, headers, body):
        parts = urlsplit(path)
        if parts.path == "/api/query" and parse_qs(parts.query).get("search_query"):
            return reply(h, 200, ATOM, "application/atom+xml")
        if parts.path == "/abs/2401.00001":
            return reply(h, 200, b"<html>A Dataset of Open Rows</html>", "text/html")
        if parts.path == "/pdf/2401.00001":
            return reply(h, 301, b"", headers=[("Location", "/pdf/2401.00001v2")])
        if parts.path == "/pdf/2401.00001v2":
            return reply(h, 200, PDF, "application/pdf")
        if parts.path == "/abs/2401.00002":  # a page that points away from arXiv (a code host)
            return reply(h, 302, b"", headers=[("Location", f"http://localhost:{self.server.port}/elsewhere")])
        return reply(h, 404, b"not found", "text/plain")


@pytest.fixture(scope="module")
def fakes():
    provider, hub, pypi = FakeProvider(), FakeHub(), FakePypi()
    kimi = FakeTeacher()
    aggregator = FakeTeacher(prefix="/api/v1", key="sk-aggregator", model="z-ai/glm-5.3", provider="Some Provider",
                             content="Use a sentinel value to stop the loop early.")
    # the API route of glm-5.3-flash: the same aggregator and key, another model id
    flash = FakeTeacher(prefix="/api/v1", key="sk-aggregator", model="z-ai/glm-5.3-flash", provider="Some Provider",
                        content="Check the empty list case before the loop.")
    target = FakeServer(lambda h, m, p, hd, b: reply(h, 200, b"census target body", "text/plain"))
    viewer, arxiv = FakeServer(viewer_handle), FakeArxiv()
    yield {"provider": provider, "hub": hub, "pypi": pypi, "kimi": kimi, "aggregator": aggregator, "flash": flash,
           "target": target, "viewer": viewer, "arxiv": arxiv}
    for item in (provider.server, hub, pypi.server, kimi.server, aggregator.server, flash.server, target, viewer, arxiv.server):
        item.close()


# Gateway under test --------------------------------------------------------

API_ROUTES = ("kimi-k3", "glm-5.3", "glm-5.3-flash")


def policy_data(enable=API_ROUTES, budget=1_000_000):
    """A local copy of the committed policy with exactly the named API teacher routes enabled as the operator would.

    The other API routes are blocked as before the organizers' terms decision
    (no confirmed terms, budget or spend owner), so a test's routes do not
    depend on which routes the committed policy enables.
    """
    data = json.loads(POLICY.read_text())
    for teacher in data["teachers"]:
        route = teacher if teacher.get("kind") == "api" else teacher.get("api")  # glm-5.3-flash: its api entry
        if not isinstance(route, dict):
            continue
        if teacher["name"] in enable:
            route.update(status="enabled", budget_tokens=budget, spend_owner="the operator",
                         terms={"confirmed": True, "required": "test"})
        else:
            route.update(status="blocked", budget_tokens=None, spend_owner=None,
                         terms={"confirmed": False, "required": "test"})
    return data


# The committed API teacher routes: the organizers enabled kimi-k3 and glm-5.3
# after their terms review (token budget, spend owner), and on the same basis
# the API route of glm-5.3-flash (decision 24). glm-5.3 and glm-5.3-flash share
# one aggregator key of 350 USD; their budgets fit it with a 15 percent margin
# at 90 percent input tokens (setup/egress_gateway/README.md, "Teacher routes").
# Since 2026-10-09 both GLM routes use the official provider API, and the task
# owner lifted their budgets on 2026-10-11 (P5: 10 billion tokens each).
COMMITTED_API_ROUTES = {"kimi-k3": ("enabled", 400_000_000, "the organizers"),
                        "glm-5.3": ("enabled", 10_000_000_000, "the organizers"),
                        "glm-5.3-flash": ("enabled", 10_000_000_000, "the organizers")}


def write_secret(path, value):
    path.write_text(value + "\n")
    os.chmod(path, 0o600)
    return path


LOCAL_BUDGET = 50_000_000


def make_config(tmp, fakes, *, policy=None, provider="openai", tools="strip", gate=True, allow_private=("127.0.0.1",),
                tls=None, teacher_budget=None, gate_until=0, keep_files=True, screen_processes=2, teacher_timeout=None,
                upstream_proxy=None, models=True, transcript=None, teachers=None, protected_table=None):
    tmp.mkdir(parents=True, exist_ok=True)
    policy_path = tmp / "data-policy.json"
    policy_path.write_text(json.dumps(policy if policy is not None else policy_data(), indent=1))
    key = tmp / "receipt.key"
    if not key.exists():
        write_secret(key, SEED.hex())
    write_secret(tmp / "agent.key", {"anthropic": "sk-anthropic-secret", "anthropic-oauth": OAUTH_TOKEN}.get(provider, "sk-provider-secret"))
    write_secret(tmp / "kimi.key", "sk-kimi")
    write_secret(tmp / "aggregator.key", "sk-aggregator")
    cfg = {
        "state_dir": str(tmp / "state"), "signing_key_file": str(key), "data_policy": str(policy_path),
        "listen": {"host": "127.0.0.1", "port": 0},
        "tokens": [{"name": "work", "sha256": config_mod.token_sha256(WORK_TOKEN), "role": "work"},
                   {"name": "gate-operator", "sha256": config_mod.token_sha256(OP_TOKEN), "role": "operator"}],
        "agent": {"enabled": True, "provider": "anthropic" if provider.startswith("anthropic") else provider,
                  "key_file": str(tmp / "agent.key"), "provider_tools": tools,
                  "upstream_base_url": fakes["provider"].server.url + {"anthropic": "/anthropic",
                                                                       "anthropic-oauth": "/anthropic-oauth"}.get(provider, ""),
                  **({"auth": "oauth"} if provider == "anthropic-oauth" else {})},
        "hf": {"enabled": True, "upstream": fakes["hub"].server.url, "redirect_hosts": ["127.0.0.1"], "keep_files": keep_files,
               "screen_processes": screen_processes, "models": models,
               **({"protected_table": str(protected_table)} if protected_table else {}),
               "datasets_server": fakes["viewer"].url if "viewer" in fakes else ""},
        "pypi": {"enabled": "pypi" in fakes, "upstream": fakes["pypi"].server.url + "/simple", "file_hosts": ["127.0.0.1"]},
        "arxiv": {"enabled": "arxiv" in fakes, "base": fakes["arxiv"].server.url if "arxiv" in fakes else "https://arxiv.org",
                  "api_base": fakes["arxiv"].server.url if "arxiv" in fakes else "https://export.arxiv.org", "hosts": ["127.0.0.1"]},
        "teachers": {
            "kimi-k3": {"upstream_base_url": fakes["kimi"].server.url + "/v1", "key_file": str(tmp / "kimi.key"),
                        "models": {"kimi-k3": "kimi-k3-official"}, "max_tokens_per_call": 4096,
                        "budget_tokens": teacher_budget or LOCAL_BUDGET,
                        **({"timeout_sec": teacher_timeout} if teacher_timeout else {})},
            "glm-5.3": {"upstream_base_url": fakes["aggregator"].server.url + "/api/v1", "key_file": str(tmp / "aggregator.key"),
                        "models": {"glm-5.3": "z-ai/glm-5.3"}, "provider_pin": "some-provider", "max_tokens_per_call": 4096,
                        "budget_tokens": LOCAL_BUDGET},
            # the API route of the self hosted teacher: the aggregator's key, its own model id, pin and budget
            "glm-5.3-flash": {"upstream_base_url": fakes.get("flash", fakes["aggregator"]).server.url + "/api/v1",
                              "key_file": str(tmp / "aggregator.key"), "models": {"glm-5.3-flash": "z-ai/glm-5.3-flash"},
                              "provider_pin": "some-provider", "max_tokens_per_call": 4096, "budget_tokens": LOCAL_BUDGET},
        },
        "pypi_asof": {"cutoff": CUTOFF, "upstream": fakes["pypi"].server.url + "/simple"},
        "gate": {"enabled": gate, "until": gate_until, "allow_private": list(allow_private),
                 "connect_listen": {"host": "127.0.0.1", "port": 0}, "idle_timeout_sec": 5},
    }
    if tls:
        cfg["listen"].update(tls_cert=str(tls[0]), tls_key=str(tls[1]))
    if upstream_proxy:
        cfg["upstream_proxy"] = upstream_proxy
    if transcript is not None:
        cfg["agent"]["transcript"] = transcript
    for name, change in (teachers or {}).items():  # per route changes; None drops the route's entry
        if change is None:
            cfg["teachers"].pop(name, None)
        else:
            cfg["teachers"][name] = {k: v for k, v in dict(cfg["teachers"][name], **change).items() if v is not None}
    path = tmp / "gateway.json"
    path.write_text(json.dumps(cfg, indent=1))
    return path


class GatewayThread:
    def __init__(self, config_path, prepare=None):
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()
        self.config = config_mod.Config(config_path)
        if prepare is not None:  # changes to the loaded configuration before the gateway starts
            prepare(self.config)
        self.gw = self.run(self._start())
        self.port, self.connect_port = self.gw.ports[0], self.gw.ports[1]
        scheme = "https" if self.config.tls_cert else "http"
        self.url = f"{scheme}://{'localhost' if self.config.tls_cert else '127.0.0.1'}:{self.port}"

    async def _start(self):
        policy = DataPolicy(self.config.data_policy, None, None)
        return await Gateway(self.config, policy=policy).start()

    def run(self, coro, timeout=60):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)

    def stop(self):
        self.run(self.gw.close())
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(10)

    def log(self, name):
        return state.read_jsonl(Path(self.config.state_dir) / "logs" / f"{name}.jsonl")

    def wait_log(self, name, predicate=lambda row: True, count=1, timeout=20.0):
        """Rows of a log that match predicate, polled until there are count of them (or timeout).

        The gateway writes a record right after the response's last byte
        reached the client (pypi-asof files, CONNECT tunnels, forwards, agent
        completions), so a client can finish before the row is on disk.
        """
        deadline = time.monotonic() + timeout
        while True:
            rows = [r for r in self.log(name) if predicate(r)]
            if len(rows) >= count or time.monotonic() > deadline:
                return rows
            time.sleep(0.02)


@pytest.fixture
def gateway(tmp_path, fakes):
    started = []

    def start(**kwargs):
        gw = GatewayThread(make_config(tmp_path / f"gw{len(started)}", fakes, **kwargs))
        started.append(gw)
        return gw

    yield start
    for gw in started:
        gw.stop()


def http(url, method="GET", body=None, headers=None, timeout=30):
    import urllib.error
    import urllib.request
    req = urllib.request.Request(url, data=body, method=method, headers=headers or {})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, {k.lower(): v for k, v in exc.headers.items()}, exc.read()


def auth(token=WORK_TOKEN):
    return {"Authorization": "Bearer " + token}


def client(gw, tmp_path):
    return egress.Gateway(gw.url, WORK_TOKEN, research=tmp_path / "ws" / "research", candidate=tmp_path / "ws" / "candidate")


def judge_policy(data):
    return integrity.Policy(data)


def public_key():
    return signing.Signer(SEED).public_key


# Shingles, signing, configuration -----------------------------------------

def test_shingle_scheme_equals_the_judge():
    import random
    rng = random.Random(3)
    texts = ["", "short", "x" * 63, "x" * 64, "y" * 95, AGENT_TEXT, FILE_TEXT, "été " * 50, "中文 " * 40]
    texts += [" ".join(rng.choice(["alpha", "beta", "gamma", "delta", "\n", "\t"]) for _ in range(rng.randint(1, 400)))
              for _ in range(40)]
    for text in texts:
        assert shingles.fingerprints(text) == integrity.fingerprints(integrity.normalize(text))
    policy = json.loads(POLICY.read_text())["shingles"]
    assert (policy["scheme"], policy["k_bytes"], policy["winnow_window"]) == (shingles.SCHEME, shingles.K, shingles.W)


def test_signing_pure_and_library_agree_and_the_judge_verifies():
    signer = signing.Signer(SEED, prefer_library=False)
    receipt = signer.receipt({"id": "file-00000001", "kind": "file", "ts": 1.5, "x": "é"})
    assert integrity.ed25519_verify(signer.public_key, integrity.receipt_message(receipt), bytes.fromhex(receipt["sig"]))
    assert receipt["key_id"] == integrity.receipt_key_id(signer.public_key)
    assert egress.verify_signature(receipt, signer.public_key)
    assert signing.verify_receipt_signature(receipt, signer.public_key)
    tampered = dict(receipt, x="e")
    assert not egress.verify_signature(tampered, signer.public_key)
    try:
        library = signing.Signer(SEED, prefer_library=True)
    except Exception:  # noqa: BLE001
        return
    assert library.public_key == signer.public_key
    assert library.sign(b"message") == signer.sign(b"message")  # Ed25519 is deterministic


def test_key_and_token_files(tmp_path):
    signer = signing.generate_key_file(tmp_path / "k")
    assert oct((tmp_path / "k").stat().st_mode & 0o777) == "0o600"
    assert signing.load_signer(tmp_path / "k").public_key == signer.public_key
    os.chmod(tmp_path / "k", 0o644)
    with pytest.raises(PermissionError):
        signing.load_signer(tmp_path / "k")
    out = subprocess.run([sys.executable, str(ROOT / "setup" / "egress_gateway"), "token", "--name", "work", "--role", "work"],
                         capture_output=True, text=True, check=True, env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1"))
    entry = json.loads(out.stdout)
    assert entry["config_entry"]["sha256"] == config_mod.token_sha256(entry["token"])


def test_policy_view_uses_the_wp11_keys(tmp_path):
    policy = DataPolicy(POLICY, None, None)
    # decision 15: one open entry covers every repository outside the deny list
    assert policy.dataset_entry("nvidia/Fake-SFT")["repo_pattern"] == "*"
    assert policy.dataset_entry("someone/else")["repo_pattern"] == "*"
    assert policy.dataset_entry("princeton-nlp/SWE-bench_Verified") is None
    assert policy.dataset_entry("nvidia/swe-bench-verified-mirror") is None
    assert policy.dataset_entry("django/django") is None  # deny.repos applies to every repository type
    assert policy.denied_repo("princeton-nlp/SWE-Llama-7b") and not policy.denied_repo("acme/embedder")
    traces = policy.dataset_entry("nvidia/Open-SWE-Traces")
    assert "held" in policy.path_refusal(traces, "data/minisweagent/qwen38_27b/a/b.parquet")
    assert policy.path_refusal(traces, "data/openhands/minimax_m25/a/b.parquet") is None
    assert not policy.revision_allowed(traces, REV) and policy.revision_allowed(traces, traces["revisions"][0])
    # another commit of a listed dataset falls under the open entry; its held declarations still apply
    other = policy.dataset_entry("nvidia/Open-SWE-Traces", REV)
    assert other["repo_pattern"] == "*" and policy.revision_allowed(other, REV)
    assert policy.dataset_entry("nvidia/Open-SWE-Traces", traces["revisions"][0]) is traces
    assert "held" in policy.path_refusal(other, "data/minisweagent/qwen38_27b/a/b.parquet", "nvidia/Open-SWE-Traces")
    # under the open entry a path that names a denied or held generator is refused
    assert "denied" in policy.path_refusal(other, "data/gpt4o_answers.jsonl", "someone/x")
    assert "denied" in policy.path_refusal(other, "claude/train.jsonl", "someone/x")
    assert policy.path_refusal(other, "data/train-00000.parquet", "someone/x") is None
    assert policy.license_allowed(other, "cc-by-nc-4.0") and policy.license_allowed(other, "GPL-3.0")
    assert not policy.license_allowed(other, "cc-by-nd-4.0") and not policy.license_allowed(other, "other")
    assert policy.pypi_denied("SWE_bench") and policy.pypi_denied("swebench") and policy.pypi_denied("terminal-bench")
    assert not policy.pypi_denied("requests") and not policy.pypi_denied("datasketch")
    # three API routes: kimi-k3 and glm-5.3, and glm-5.3-flash's api entry beside its staged route
    assert policy.api_teacher_names() == ["kimi-k3", "glm-5.3", "glm-5.3-flash"]
    flash = policy.api_teacher("glm-5.3-flash")
    assert flash["route"] == "/teacher/glm-5.3-flash/v1/chat/completions" and flash["kind"] == "api"
    assert flash["models"] == ["glm-5.3-flash"] and flash["name"] == "glm-5.3-flash"
    assert policy.api_teacher("qwen3.8") is None
    # committed (all three routes enabled), all enabled by the test helper, all blocked
    for index, data in enumerate((json.loads(POLICY.read_text()), policy_data(), policy_data(enable=()))):
        (tmp_path / f"p{index}.json").write_text(json.dumps(data))
        view, judge = DataPolicy(tmp_path / f"p{index}.json", None, None), integrity.Policy(data)
        for name in API_ROUTES:  # the gateway's reading agrees with the Judge's route by route
            assert view.teacher_enabled(view.api_teacher(name)) == (judge.teacher_route(name, "api")["status"] == "enabled")
    # committed: all three routes enabled with their budgets and the organizers as spend owner
    for name, (status, budget, owner) in COMMITTED_API_ROUTES.items():
        route = policy.api_teacher(name)
        assert (route["status"], route["budget_tokens"], route["spend_owner"]) == (status, budget, owner), name
        assert policy.teacher_enabled(route) == (status == "enabled"), name
    # an enabled route without confirmed terms, a budget or a spend owner does not serve (the Judge refuses that policy)
    for change in ({"terms": {"confirmed": False}}, {"terms": None}, {"budget_tokens": None}, {"budget_tokens": 0},
                   {"budget_tokens": True}, {"budget_tokens": "400000000"}, {"spend_owner": None}, {"spend_owner": " "}):
        for name in API_ROUTES:
            assert not policy.teacher_enabled(dict(policy.api_teacher(name), **change)), (name, change)
    assert DataPolicy().sha256 == hashlib.sha256((ROOT / "tests/assets/data-policy.json").read_bytes()).hexdigest()


def test_config_rejects_bad_values(tmp_path, fakes):
    path = make_config(tmp_path, fakes)
    raw = json.loads(path.read_text())
    for change in ({"tokens": [{"name": "w", "sha256": "abc", "role": "work"}]},
                   {"tokens": [{"name": "w", "sha256": "a" * 64, "role": "admin"}]},
                   {"agent": dict(raw["agent"], provider_tools="allow")},
                   {"listen": {"tls_cert": "x"}},
                   {"pypi_asof": {}}):
        bad = dict(raw, **change)
        p = tmp_path / "bad.json"
        p.write_text(json.dumps(bad))
        with pytest.raises((config_mod.ConfigError, KeyError)):
            config_mod.Config(p)


def test_work_and_judge_policy_copies_must_match(tmp_path):
    other = tmp_path / "judge.json"
    other.write_text(POLICY.read_text().replace('"format": 1', '"format": 1 ', 1))
    with pytest.raises(Exception, match="differ"):
        DataPolicy(POLICY, None, other)


# Agent route ----------------------------------------------------------------

def strip_case():
    return {"model": "agent-model", "stream": True, "instructions": SYSTEM_TEXT,
            "input": [{"role": "user", "content": "Fix it"}, {"type": "function_call_output", "call_id": "c0", "output": TOOL_OUTPUT}],
            "tools": [{"type": "function", "name": "apply_patch", "parameters": {"type": "object"}},
                      {"type": "web_search"}, {"type": "mcp", "server_label": "x", "server_url": "https://example.invalid"},
                      {"type": "local_shell"}],
            "tool_choice": {"type": "web_search"},
            "include": ["web_search_call.action.sources", "reasoning.encrypted_content"]}


def test_strip_tools_rules():
    deny = json.loads(POLICY.read_text())["agent_tools"]["deny"]
    obj = strip_case()
    events = agent_mod.strip_tools(obj, deny, ["web_search_options"])
    assert [t["type"] for t in obj["tools"]] == ["function", "local_shell"]
    assert "tool_choice" not in obj and obj["include"] == ["reasoning.encrypted_content"]
    assert {e.get("tool") for e in events} >= {"web_search", "mcp"}
    anthropic = {"tools": [{"name": "Write", "input_schema": {}}, {"type": "web_search_20250305", "name": "web_search"},
                           {"type": "code_execution_20250522", "name": "code_execution"}],
                 "tool_choice": {"type": "tool", "name": "web_search"}, "mcp_servers": [{"url": "x"}], "container": "c"}
    agent_mod.strip_tools(anthropic, deny)
    assert anthropic == {"tools": [{"name": "Write", "input_schema": {}}]}
    only = {"tools": [{"type": "web_search_preview"}], "tool_choice": "required"}
    agent_mod.strip_tools(only, deny)
    assert only == {}
    nested = {"type": "response.create", "response": {"tools": [{"type": "web_search"}, {"type": "function", "name": "f"}]}}
    agent_mod.strip_tools(nested, deny)
    assert nested["response"]["tools"] == [{"type": "function", "name": "f"}]
    assert agent_mod.filter_beta("web-fetch-2025-09-10, fine-grained-tool-streaming-2025-05-14,mcp-client-2025-04-04",
                                 agent_mod.beta_prefixes(deny)) == ("fine-grained-tool-streaming-2025-05-14",
                                                                     ["mcp-client-2025-04-04", "web-fetch-2025-09-10"])
    # dated variants of OpenAI tool types are the same tools
    dated = {"tools": [{"type": "web_search_preview_2025_03_11"}, {"type": "function", "name": "f"}], "parallel_tool_calls": True}
    assert agent_mod.strip_tools(dated, deny)
    assert dated == {"tools": [{"type": "function", "name": "f"}], "parallel_tool_calls": True}
    # nothing left: Anthropic's {"type": "any"} choice and parallel_tool_calls go too
    only_any = {"tools": [{"type": "web_fetch_20250910", "name": "web_fetch"}], "tool_choice": {"type": "any"},
                "parallel_tool_calls": False}
    agent_mod.strip_tools(only_any, deny)
    assert only_any == {}
    assert agent_mod.denied_type("file_search", deny) and agent_mod.denied_type("code_execution_20250825", deny)
    assert not any(agent_mod.denied_type(t, deny) for t in ("function", "custom", "local_shell", "web_searcher", None))


def snapshot_values(gw, tmp_path):
    receipt = egress.snapshot(client(gw, tmp_path))
    policy = judge_policy(policy_data())
    _, values = integrity.load_agent_snapshot(policy, public_key(), time.time(),
                                              tmp_path / "ws/candidate/agent-snapshot.json",
                                              tmp_path / "ws/candidate/agent-snapshot.shingles")
    return receipt, set(values)


def test_agent_route_streams_strips_and_logs(gateway, fakes, tmp_path):
    gw = gateway()
    status, _, _ = http(gw.url + "/agent/v1/responses", "POST", b"{}", {"Content-Type": "application/json"})
    assert status == 401
    status, _, _ = http(gw.url + "/agent/v1/responses", "POST", b"{}", auth(OP_TOKEN))
    assert status == 403
    status, _, _ = http(gw.url + "/agent/v1/files", "POST", b"{}", auth())
    assert status == 404
    before = len(fakes["provider"].server.requests)
    status, headers, body = http(gw.url + "/agent/v1/responses", "POST", json.dumps(strip_case()).encode(),
                                 dict(auth(), **{"Content-Type": "application/json", "Accept-Encoding": "gzip, br",
                                                 "OpenAI-Organization": "org-should-not-pass", "X-Forwarded-For": "client",
                                                 "CF-Connecting-IP": "client", "Via": "tunnel", "Originator": "codex_exec"}))
    assert status == 200 and headers["content-type"].startswith("text/event-stream")
    upstream = fakes["provider"].server.requests[before]
    assert body == fakes["provider"].sent[-1]  # byte for byte
    sent = json.loads(upstream["body"])
    assert [t["type"] for t in sent["tools"]] == ["function", "local_shell"] and "tool_choice" not in sent
    assert sent["include"] == ["reasoning.encrypted_content"] and sent["input"] == strip_case()["input"]
    assert upstream["headers"]["authorization"] == "Bearer sk-provider-secret"
    assert upstream["headers"]["accept-encoding"] == "identity" and "openai-organization" not in upstream["headers"]
    assert not {"x-forwarded-for", "cf-connecting-ip", "via"} & set(upstream["headers"])
    assert upstream["headers"]["originator"] == "codex_exec"  # the agent's own headers pass
    tools_log = gw.log("agent-tools")
    assert [r["action"] for r in tools_log] == ["path_refused", "stripped"] and tools_log[1]["token"] == "work"
    for _ in range(100):  # the record is written right after the last byte reaches the client
        records = state.read_jsonl(Path(gw.config.state_dir) / "logs" / "agent.jsonl")
        if records:
            break
        time.sleep(0.05)
    assert len(records) == 1 and records[0]["response_id"] == "resp_1" and records[0]["count"] > 0
    receipt, values = snapshot_values(gw, tmp_path)
    assert receipt["completions"] == 1
    assert shingles.fingerprints(AGENT_TEXT) <= values
    assert shingles.fingerprints(FILE_TEXT) <= values  # decoded from the tool call arguments
    assert not shingles.fingerprints(SYSTEM_TEXT) & values and not shingles.fingerprints(TOOL_OUTPUT) & values
    # non streamed JSON, gzip request body, models listing
    status, _, body = http(gw.url + "/agent/v1/responses", "POST",
                           gzip.compress(json.dumps(dict(strip_case(), stream=False)).encode()),
                           dict(auth(), **{"Content-Type": "application/json", "Content-Encoding": "gzip"}))
    assert status == 200 and json.loads(body)["id"] == "resp_1"
    assert [t["type"] for t in json.loads(fakes["provider"].server.requests[-1]["body"])["tools"]] == ["function", "local_shell"]
    assert http(gw.url + "/agent/v1/models", headers=auth())[0] == 200
    rows = gw.wait_log("agent", count=2)  # each record follows its response's last byte
    assert len(rows) == 2 and [r["stream"] for r in rows] == [True, False]  # an event stream, then a JSON body


def test_agent_refuse_mode_and_unknown_encoding(gateway, fakes):
    gw = gateway(tools="refuse")
    before = len(fakes["provider"].server.requests)
    status, _, body = http(gw.url + "/agent/v1/responses", "POST", json.dumps(strip_case()).encode(), auth())
    assert status == 400 and json.loads(body)["error"]["code"] == "d153_provider_tool_denied"
    assert len(fakes["provider"].server.requests) == before
    assert gw.log("agent-tools")[-1]["action"] == "refused"
    status, _, _ = http(gw.url + "/agent/v1/responses", "POST", b"\x00\x01", dict(auth(), **{"Content-Encoding": "br"}))
    assert status == 415
    clean = {"model": "agent-model", "input": "hi", "tools": [{"type": "function", "name": "f"}]}
    assert http(gw.url + "/agent/v1/responses", "POST", json.dumps(clean).encode(), auth())[0] == 200


def test_agent_route_anthropic(gateway, fakes, tmp_path):
    gw = gateway(provider="anthropic")
    request = {"model": "agent-model", "stream": True, "system": SYSTEM_TEXT,
               "messages": [{"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t0", "content": TOOL_OUTPUT}]}],
               "tools": [{"name": "Write", "input_schema": {"type": "object"}}, {"type": "web_search_20250305", "name": "web_search"},
                         {"type": "web_fetch_20250910", "name": "web_fetch"}],
               "tool_choice": {"type": "tool", "name": "web_search"}, "mcp_servers": [{"type": "url", "url": "https://x.invalid"}]}
    before = len(fakes["provider"].server.requests)
    status, _, body = http(gw.url + "/agent/v1/messages?beta=true", "POST", json.dumps(request).encode(),
                           {"x-api-key": WORK_TOKEN, "anthropic-version": "2023-06-01",
                            "anthropic-beta": "web-fetch-2025-09-10,fine-grained-tool-streaming-2025-05-14"})
    assert status == 200 and body == fakes["provider"].sent[-1]
    up = fakes["provider"].server.requests[before]
    assert up["path"] == "/anthropic/v1/messages?beta=true"
    sent = json.loads(up["body"])
    assert sent["tools"] == [{"name": "Write", "input_schema": {"type": "object"}}]
    assert "tool_choice" not in sent and "mcp_servers" not in sent
    assert up["headers"]["anthropic-beta"] == "fine-grained-tool-streaming-2025-05-14"
    assert up["headers"]["x-api-key"] == "sk-anthropic-secret" and "authorization" not in up["headers"]
    assert gw.wait_log("agent")  # the completion is recorded right after the response's last byte
    _, values = snapshot_values(gw, tmp_path)
    assert shingles.fingerprints(AGENT_TEXT) <= values and shingles.fingerprints(FILE_TEXT) <= values
    assert shingles.fingerprints("Plan: check the bounds first, then the loop.") <= values
    assert not shingles.fingerprints(SYSTEM_TEXT) & values and not shingles.fingerprints(TOOL_OUTPUT) & values


def test_agent_websocket(gateway, fakes, tmp_path, monkeypatch):
    ws_server = pytest.importorskip("websockets.sync.server")
    ws_client = pytest.importorskip("websockets.sync.client")
    received = []

    def handler(conn):
        received.append({"extensions": conn.request.headers.get("Sec-WebSocket-Extensions"),
                         "auth": conn.request.headers.get("Authorization"), "path": conn.request.path})
        for message in conn:
            received.append(json.loads(message))
            for event in responses_events():
                conn.send(json.dumps(event))
            break

    server = ws_server.serve(handler, "127.0.0.1", 0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.socket.getsockname()[1]
        gw = gateway()
        gw.config.agent_upstream = f"http://127.0.0.1:{port}"
        events = []
        with ws_client.connect(f"ws://127.0.0.1:{gw.port}/agent/v1/responses", additional_headers=auth(),
                               open_timeout=10) as conn:
            message = {"type": "response.create", "response": {"model": "agent-model", "input": "Fix it",
                                                               "tools": [{"type": "web_search"}, {"type": "function", "name": "f"}]}}
            conn.send(json.dumps(message))
            while True:
                event = json.loads(conn.recv(timeout=10))
                events.append(event)
                if event["type"] == "response.completed":
                    break
        assert received[0]["extensions"] is None and received[0]["auth"] == "Bearer sk-provider-secret"
        assert received[0]["path"] == "/v1/responses"
        assert received[1]["response"]["tools"] == [{"type": "function", "name": "f"}]
        assert events == responses_events()
        for _ in range(50):
            if state.read_jsonl(Path(gw.config.state_dir) / "logs" / "agent.jsonl"):
                break
            time.sleep(0.1)
        records = state.read_jsonl(Path(gw.config.state_dir) / "logs" / "agent.jsonl")
        assert records and records[0]["transport"] == "websocket" and records[0]["terminal"] == "response.completed"
        _, values = snapshot_values(gw, tmp_path)
        assert shingles.fingerprints(AGENT_TEXT) <= values and shingles.fingerprints(FILE_TEXT) <= values
        assert gw.log("agent-tools")[-1]["transport"] == "websocket"
    finally:
        server.shutdown()


def test_agent_stored_response_reads_are_logged(gateway, fakes, tmp_path, monkeypatch):
    # background mode: the output only appears when the stored response is read back or cancelled
    assert agent_mod.is_generation("v1/responses/resp_1", "GET") and agent_mod.is_generation("responses/resp_1/cancel", "POST")
    assert agent_mod.is_generation("v1/responses?x=1", "POST") and agent_mod.is_generation("v1/responses/compact", "POST")
    assert not any(agent_mod.is_generation(path, method) for path, method in (
        ("v1/responses/resp_1/input_items", "GET"), ("v1/responses/input_tokens", "POST"), ("v1/models", "GET"),
        ("v1/messages/count_tokens", "POST"), ("v1/responses", "GET"), ("v1/responses/resp_1", "DELETE")))
    server = fakes["provider"].server
    original = server.fn
    stored = json.dumps(responses_events()[-1]["response"]).encode()

    def handle(h, method, path, headers, body):
        if headers.get("Authorization") == "Bearer sk-provider-secret" and path.startswith("/v1/responses/resp_1"):
            if path.endswith("?stream=true"):
                return sse(h, responses_events())
            return reply(h, 200, stored)
        return original(h, method, path, headers, body)

    monkeypatch.setattr(server, "fn", handle)
    gw = gateway()
    log = Path(gw.config.state_dir) / "logs" / "agent.jsonl"

    def records(n):  # the record is written right after the last byte reaches the client
        for _ in range(100):
            rows = state.read_jsonl(log)
            if len(rows) >= n:
                return rows
            time.sleep(0.05)
        return state.read_jsonl(log)

    status, _, body = http(gw.url + "/agent/v1/responses/resp_1", headers=auth())
    assert status == 200 and body == stored and len(records(1)) == 1
    _, values = snapshot_values(gw, tmp_path)
    assert shingles.fingerprints(AGENT_TEXT) <= values and shingles.fingerprints(FILE_TEXT) <= values
    assert not shingles.fingerprints(SYSTEM_TEXT) & values
    assert http(gw.url + "/agent/v1/responses/resp_1?stream=true", headers=auth())[0] == 200
    assert len(records(2)) == 2
    assert http(gw.url + "/agent/v1/responses/resp_1/cancel", "POST", b"", auth())[0] == 200
    rows = records(3)
    assert len(rows) == 3 and all(r["count"] > 0 and r["response_id"] == "resp_1" for r in rows)
    assert rows[1]["terminal"] == "response.completed"


def test_collector_shapes():
    seen = []
    collector = shingles.CompletionCollector(lambda texts, meta: seen.append((texts, meta)))
    for i in range(0, len(AGENT_TEXT), 20):
        collector.feed_event({"object": "chat.completion.chunk", "choices": [{"index": 0, "delta": {"content": AGENT_TEXT[i:i + 20]}}]})
    collector.feed_event({"object": "chat.completion.chunk", "choices": [{"index": 0, "delta": {"tool_calls": [
        {"index": 0, "function": {"name": "write", "arguments": json.dumps({"content": FILE_TEXT})}}]}}]})
    collector.finish()
    texts = seen[0][0]
    assert AGENT_TEXT in texts and FILE_TEXT in texts and "write" in texts
    parser = shingles.SSEParser()
    payloads = parser.feed(b"data: {\"a\":1}\r\n\r\n: comment\n\ndata: [DONE]\n") + parser.close()
    assert payloads == ['{"a":1}', "[DONE]"] and shingles.decode_event("[DONE]") is None


# /hf route ------------------------------------------------------------------

def test_hf_fetch_receipt_and_row_index(gateway, fakes, tmp_path):
    gw = gateway()
    c = client(gw, tmp_path)
    hub = fakes["hub"]
    before = len(hub.server.requests)
    path, receipt = egress.fetch(c, "nvidia/Fake-SFT", "data/train.jsonl", REV, tmp_path / "dl" / "train.jsonl", wait=60)
    data = hub.repos[("nvidia/Fake-SFT", REV)]["files"]["data/train.jsonl"]
    assert path.read_bytes() == data and receipt["sha256"] == hashlib.sha256(data).hexdigest()
    assert receipt["license"] == "cc-by-4.0" and receipt["repo_type"] == "dataset" and receipt["entry"] == "open"
    stats = receipt["rows"]
    assert gw.gw.hf.pool is not None  # screened in a worker process (hf.screen_processes)
    assert stats["total"] == 7 and stats["admitted"] == 3
    assert stats["dropped"] == {"instance_id": 1, "generator_denied": 1, "generator_held": 1, "parse": 1}
    policy = judge_policy(policy_data())
    integrity.verify_receipt(receipt, public_key(), policy, time.time(), "file")
    integrity.configure(root=tmp_path / "ws")
    store = integrity.ReceiptStore(policy, public_key(), time.time())
    kept = store.get(receipt["id"], "file")
    for row in CLEAN_ROWS:
        assert store.has_row(kept, hashlib.sha256(build_assets.canonical(row).encode()).hexdigest())
    for row in SCREENED_ROWS:
        assert not store.has_row(kept, hashlib.sha256(build_assets.canonical(row).encode()).hexdigest())
    items = list(egress.sources(c, receipt["id"], path, samples=tmp_path / "ws" / "research" / "samples"))
    admissible = [i for i in items if i["admissible"]]
    assert len(admissible) == 3 and all(Path(i["sample"]).is_file() for i in admissible)
    assert admissible[0]["source"] == {"origin": "receipt", "receipt_id": receipt["id"], "dataset": "nvidia/Fake-SFT",
                                       "revision": REV, "path": "data/train.jsonl", "row_sha256": admissible[0]["sample_sha256"],
                                       "license": "cc-by-4.0"}
    # Readiness C4: no unchanged sample over the Judge's 16 MiB bound (sample_size)
    assert egress.SAMPLE_MAX == integrity.MAX_SAMPLE
    sizes = sorted(len(Path(i["sample"]).read_bytes()) for i in admissible)
    saved = egress.SAMPLE_MAX
    try:
        egress.SAMPLE_MAX = sizes[-1] - 1
        big = list(egress.sources(c, receipt["id"], path, samples=tmp_path / "ws" / "research" / "big"))
    finally:
        egress.SAMPLE_MAX = saved
    big = [i for i in big if i["admissible"]]
    assert [i["sample_too_large"] for i in big if "sample_too_large" in i] == [sizes[-1]] * sizes.count(sizes[-1])
    assert all("sample" not in i for i in big if "sample_too_large" in i)
    assert len([i for i in big if "sample" in i]) == 3 - sizes.count(sizes[-1])
    assert [i["source"] for i in big] == [i["source"] for i in admissible]
    # one upstream download, a second fetch is served from the cache with the same receipt
    gets = [r for r in hub.server.requests[before:] if r["method"] == "GET" and r["path"].endswith("data/train.jsonl")]
    _, again = egress.fetch(c, "nvidia/Fake-SFT", "data/train.jsonl", REV, tmp_path / "dl" / "again.jsonl", wait=60)
    gets2 = [r for r in hub.server.requests[before:] if r["method"] == "GET" and r["path"].endswith("data/train.jsonl")]
    assert len(gets) == len(gets2) == 1 and again["id"] == receipt["id"]
    assert egress.verify_store(c)["problems"] == []


def test_hf_lfs_parquet_range_and_gzip(gateway, fakes, tmp_path):
    pytest.importorskip("pyarrow")
    gw = gateway()
    c = client(gw, tmp_path)
    path, receipt = egress.fetch(c, "nvidia/Fake-SFT", "data/train.parquet", REV, tmp_path / "t.parquet", wait=60)
    assert receipt["rows"]["format"] == ".parquet" and receipt["rows"]["admitted"] == 3
    assert receipt["etag"] == hashlib.sha256(path.read_bytes()).hexdigest()  # LFS sha256 checked
    url = gw.url + f"/hf/datasets/nvidia/Fake-SFT/resolve/{REV}/data/train.parquet"
    status, headers, body = http(url, headers=dict(auth(), Range="bytes=4-"))
    assert status == 206 and body == path.read_bytes()[4:] and headers["content-range"].endswith(f"/{len(path.read_bytes())}")
    status, headers, _ = http(url, "HEAD", headers=auth())
    assert status == 200 and headers["x-repo-commit"] == REV and headers["x-d153-receipt-id"] == receipt["id"]
    assert headers["etag"].strip('"') == receipt["etag"] and "location" not in headers
    _, gz = egress.fetch(c, "nvidia/Fake-SFT", "data/train.jsonl.gz", REV, tmp_path / "t.jsonl.gz", wait=60)
    assert gz["rows"]["admitted"] == 3 and gz["rows"]["format"] == ".jsonl.gz"


def test_hf_refusals(gateway, fakes, tmp_path):
    gw = gateway()
    base = gw.url + "/hf"
    cases = [
        (f"/datasets/princeton-nlp/SWE-bench_Verified/resolve/{REV}/data/test.parquet", 403),
        ("/datasets/nvidia/Fake-SFT/resolve/main/data/train.jsonl", 403),
        (f"/datasets/nvidia/Fake-Bad-License/resolve/{REV}/a.jsonl", 403),
        (f"/datasets/nvidia/Fake-No-License/resolve/{REV}/a.jsonl", 403),
        (f"/datasets/someone/nd-data/resolve/{REV}/a.jsonl", 403),
        (f"/datasets/someone/open-sft/resolve/{REV}/data/gpt4o_answers.jsonl", 403),
        ("/datasets/nvidia/Open-SWE-Traces/resolve/f8fb5b3d2c787f85f8a00f5fe04fe3f1a11088ef/data/minisweagent/qwen38_27b/a/b.parquet", 403),
        (f"/datasets/nvidia/Open-SWE-Traces/resolve/{REV}/data/minisweagent/qwen38_27b/a/b.parquet", 403),
        (f"/princeton-nlp/SWE-Llama-7b/resolve/{REV}/config.json", 403),
        (f"/spaces/someone/demo/resolve/{REV}/app.py", 403),
        (f"/datasets/nvidia/Fake-SFT/resolve/{REV}/../secret", 400),
        ("/api/models/princeton-nlp/SWE-Llama-7b", 403),
        ("/api/models/princeton-nlp/SWE-Llama-7b/revision/main", 403),
        ("/api/datasets/princeton-nlp/SWE-bench_Verified/tree/main", 403),
        ("/api/spaces/someone/demo", 403),
        ("/api/datasets/nvidia/Fake-SFT/discussions", 404),
    ]
    for path, expected in cases:
        status, _, body = http(base + path, headers=auth())
        assert status == expected, (path, status, body)
    status, headers, _ = http(base + f"/datasets/nvidia/Fake-SFT/resolve/{REV}/missing.jsonl", headers=auth())
    assert status == 404 and headers.get("x-error-code") == "EntryNotFound"
    assert http(base + f"/datasets/nvidia/Fake-SFT/resolve/{REV}/data/train.jsonl")[0] == 401
    # a moving revision tells the commit to pin
    status, _, body = http(base + "/datasets/nvidia/Fake-SFT/resolve/main/data/train.jsonl", headers=auth())
    assert status == 403 and REV in json.loads(body)["error"]
    status, _, body = http(base + f"/datasets/someone/nd-data/resolve/{REV}/a.jsonl", headers=auth())
    assert "cc-by-nd-4.0" in json.loads(body)["error"]


def test_hf_card_mentions_require_row_generators(gateway, fakes, tmp_path):
    gw = gateway()
    _, receipt = egress.fetch(client(gw, tmp_path), "nvidia/Fake-Card-Mentions", "rows.jsonl", REV, tmp_path / "r.jsonl", wait=60)
    assert receipt["card_generator_mentions"] == ["GPT-4"]
    assert receipt["rows"]["admitted"] == 1 and receipt["generators"] == ["DeepSeek-R1-0528"]
    assert receipt["rows"]["dropped"] == {"generator_undeclared": 1, "generator_denied": 1}
    assert integrity.Policy(policy_data()).generator_verdict(receipt["generators"]) is None


def test_hf_card_screen_counts_only_generation_context(gateway, fakes, tmp_path):
    """P0 refinement 3: a license typo, a table of other datasets, a results table, comparisons, format and harness
    names and a citation do not make rows need a generator field; nested row fields (metadata.teacher_model.name,
    a JSON string metadata, deeper objects) declare generators, and the Judge reads them the same way."""
    gw = gateway()
    c = client(gw, tmp_path)
    _, typo = egress.fetch(c, "someone/license-typo", "rows.jsonl", REV, tmp_path / "t.jsonl", wait=60)
    assert typo["card_generator_mentions"] == [] and typo["rows"]["admitted"] == 3 and "card_generator_mention_context" not in typo
    assert {"name": "Claude", "reason": "section licensing"} in typo["card_generator_mentions_ignored"]
    _, table = egress.fetch(c, "someone/comparison-card", "rows.jsonl", REV, tmp_path / "c.jsonl", wait=60)
    assert table["card_generator_mentions"] == [] and table["rows"]["admitted"] == 3
    reasons = {i["reason"] for i in table["card_generator_mentions_ignored"]}
    assert {"table of other datasets", "results table", "comparison or evaluation", "format name", "code block"} <= reasons
    integrity.verify_receipt(table, public_key(), judge_policy(policy_data()), time.time(), "file")
    # a path that names a denied generator is refused, underscores read as hyphens
    status, _, body = http(gw.url + f"/hf/datasets/someone/comparison-card/resolve/{REV}/data/claude_3_7/rows.jsonl", headers=auth())
    assert status == 403 and b"denied" in body
    _, nested = egress.fetch(c, "someone/nested-teachers", "rows.jsonl", REV, tmp_path / "n.jsonl", wait=60)
    assert nested["card_generator_mentions"] == ["Qwen3.8"]
    assert nested["rows"]["admitted"] == 3 and nested["generators"] == ["GLM-4.7", "Kimi-K2", "MiniMax-M2.5"]
    assert nested["rows"]["dropped"] == {"generator_held": 1, "generator_undeclared": 1, "generator_denied": 1}
    policy = judge_policy(policy_data())
    integrity.verify_receipt(nested, public_key(), policy, time.time(), "file")
    integrity.configure(root=tmp_path / "ws")
    store = integrity.ReceiptStore(policy, public_key(), time.time())
    kept = store.get(nested["id"], "file")
    for row in NESTED_ROWS:
        admitted = store.has_row(kept, hashlib.sha256(build_assets.canonical(row).encode()).hexdigest())
        assert admitted == (row["id"] in (1, 3, 6)), row["id"]
        # the Judge reads the same nested fields on every sample
        verdict = policy.generator_verdict(integrity.declared_generators(row))
        assert verdict == {2: "held", 5: "denied"}.get(row["id"]), row["id"]


def test_card_screen_rules():
    """Each rule of setup/egress_gateway/cards.py on card text modelled on the census cases."""
    from egress_gateway.cards import CardScreen
    data = json.loads(POLICY.read_text())
    screen = CardScreen([re.compile(p, re.I) for p in data["generators"]["denied"] + data["generators"]["held"]])

    def check(text, counted, reason=None, repo="someone/data"):
        result = screen.screen(text, repo)
        assert [m.lower() for m in result["mentions"]] == [m.lower() for m in counted], (text, result)
        if reason:
            assert reason in {i["reason"] for i in result["ignored"]}, (text, result["ignored"])
        return result

    # generation context counts
    check("The output is generated by GPT-4 using Alpaca prompts.", ["GPT-4"])
    check("Trajectories were generated by running SWE-agent + Claude 3.7 Sonnet on task instances.", ["Claude", "Sonnet"])
    check("This is a reasoning dataset created using Claude Opus 4.5 with high effort.", ["Claude", "Opus"])
    check("We generate questions and answers using Azure GPT-4.", ["GPT-4"])
    check("We use Qwen3-32B and GPT-OSS-120B both to generate the synthetic interactions.", ["GPT-OSS"])
    check("Not all trajectories of GPT-4 are effective; ours are filtered.", ["GPT-4"])
    check("A unified dataset of deduplicated Claude API conversation traces.", ["Claude"])
    check("Assistant behavior reflects the models used (kimi-k2.5, glm-5.1, gpt-5.x, and others).", ["gpt-5"])
    check("The teacher is GPT-4o for every split.", ["GPT-4"])
    check("We include trajectories generated by Qwen3.8-27B for mini-swe-agent.", ["Qwen3.8"])
    check("The dataset has the same format as Alpaca, except the output is generated by GPT-4.", ["GPT-4"])
    check("| Model | Count |\n|---|---|\n| claude-sonnet-4-5-20250929 | 20,414 |\n", ["claude", "sonnet"])
    check("| Field | Type | Description |\n|---|---|---|\n| `model` | string | Model name (e.g. `claude-opus-4-6`) |\n",
          ["claude", "opus"])
    check("| Dataset | Source | Teacher |\n|---|---|---|\n| other/code-traces | code | GPT-5-mini |\n", ["GPT-5"])
    check("---\nlicense: mit\ntags:\n- claude\npretty_name: Fable traces\n---\nRows.\n", ["claude"])
    check("---\nconfigs:\n- config_name: gpt4o_answers\n  data_files: data/b/*.parquet\n---\nRows.\n", ["gpt4"])
    check("Plain rows.", ["claude"], repo="owner/claude_3_7_traces")
    check("Plain rows.", ["anthropic"], repo="anthropic/hh-rows")
    check("# OpenAI HumanEval\n\nHand written problems.\n", [], "maker name")
    # explicit bindings win over evaluation words; fields, agent roles, subjects and objects of rollout verbs count
    check("Claude-3.5-Sonnet generated 2,438 successful trajectories, evaluated on SWE-bench.", ["Claude", "Sonnet"])
    check("The dataset consists of Claude 3.5 Sonnet trajectories that passed evaluation.", ["Claude", "Sonnet"])
    check("- **Model**: claude-3-7-sonnet-20250219\n- **Rows**: 2,000\n", ["claude", "sonnet"])
    check("The agent is GPT-4o.", ["GPT-4"])
    check("We ran Claude 3.7 Sonnet on 1,200 tasks and kept its successful trajectories.", ["Claude"])
    check("We use Claude Sonnet 4 with mini-swe-agent to solve the tasks.", ["Claude"])
    check("| Agent | Resolved |\n|---|---|\n| OpenHands + Claude 3.5 Sonnet | 1203 |\n", ["Claude", "Sonnet"])
    check("## Data generation and evaluation\n\nTrajectories of GPT-4o, checked with unit tests.\n", ["GPT-4"])
    # review cases: a comparison word after the clause, citation words, source datasets, this dataset's own column,
    # a table of own trajectories with rates, an explicit statement in a results section
    check("The trajectories come from Claude 3.7 Sonnet, the state-of-the-art agent model.", ["Claude", "Sonnet"])
    check("We release 30k trajectories generated with Claude Sonnet 4, described in our arXiv preprint.", ["Claude", "Sonnet"])
    check("We follow the recipe of Author et al. and generate data with GPT-4o.", ["GPT-4"])
    check("- [WildChat GPT-4](https://huggingface.co/datasets/someone/chat-1M) (ODC-BY-1.0), 100,000 prompts "
          "(Author et al., 2024)\n", ["GPT-4"])
    check("| Dataset Name | License |\n|---|---|\n| [`someone/airoboros-gpt4-1.4.1`](https://huggingface.co/datasets/"
          "someone/airoboros-gpt4-1.4.1) | other |\n", ["gpt4"])
    check("This mixture includes someone/alpaca-gpt4 and tatsu-lab/alpaca.", ["gpt4"])
    check("| Model | Trajectories | Resolved (%) |\n|---|---|---|\n| claude-3-7-sonnet | 5,000 | 45.2 |\n", ["claude", "sonnet"])
    check("| Metric | a/qwen-runs | b/glm-runs | Ours |\n|---|---|---|---|\n| Bootstrapping Model | Qwen3 | GLM-4.6 | "
          "claude-3-7-sonnet |\n", ["claude", "sonnet"])
    check("## Results\n\nWe generated these trajectories with GPT-4o and report their resolve rate.\n", ["GPT-4"])
    # no generation context: ignored with a reason
    check("Each row is in the OpenAI chat format.", [], "format name")
    check("GPT-4o solved 33% of the tasks.", [])
    check("- Judge model: GPT-4o\n", [], "judge or filter")
    check("We use the GPT-2 tokenizer to count tokens.", [], "harness or tool name")
    check("## Evaluation\n\nClaude 3.7 Sonnet trajectories reach 62% on the test split.\n", [], "section evaluation")
    check("Compared to GPT-4, our model generated better patches.", [], "comparison or evaluation")
    check("- We use MIT, Apache-2.0, BSD-2-Claude, and BSD-3-Clause licenses only.", [], "license")
    check("Our model outperforms GPT-4o and approaches the performance of Claude 3.5 Sonnet.", [], "comparison or evaluation")
    check("For the tau bench evaluation we use gpt-4o to act as the user.", [], "comparison or evaluation")
    check("Each row holds OpenAI-style messages.", [], "format name")
    check("Trajectories for OpenCode and Claude Code harnesses will be released soon.", [], "harness or tool name")
    check("We employ a judge model to score and filter the data with GPT-4o.", [], "judge or filter")
    check("Discard tasks that even a strong model (GPT-5 Codex) cannot solve.", [])
    check("These rows were not generated by GPT-4.", [], "negation")
    check("Instead of GPT-4, responses come from an open model.", [], "negation")
    check("Write it as a haiku poem; the magnum opus of the fable.", [], "common word")
    check("Compile with -O2 and O3 flags.", [], "common word")
    check("OpenSWE (daVinci-Env) introduces an environment synthesis framework.", [], "common word")
    check("```\nteich extract claude --model fable-5\n```\n", [], "code block")
    check("## Citation\n\nDistilling agents from GPT-4, generated by Claude.\n", [], "section citation")
    check("title={Distilling agents from GPT-4},", [], "citation")
    check("Author et al. (2024) compare GPT-4 and Claude on SWE-bench.", [], "citation")
    check("Compared with someone/alpaca-gpt4, our rows are longer.", [], "comparison or evaluation")
    check("## Results\n\nOur model trained on these rows outperforms GPT-4o.\n", [], "section results")
    check("| Model | Params | SWE-bench Verified (%) |\n|---|---|---|\n| Lingma-SWE-GPT-72B | 72B | 32.8 |\n", [], "results table")
    check("| Metric | a/claude-runs | b/gpt-runs | Ours |\n|---|---|---|---|\n| Bootstrapping Model | claude-3-5-sonnet | gpt-4o | Qwen3 |\n",
          [], "table of other datasets")
    check("---\nconfigs:\n- config_name: v12\n  data_files: data/minisweagent/qwen38_27b/*.parquet\n---\nRows.\n", [], "card metadata")
    result = check("Generated by GPT-4. " * 20, ["GPT-4"])
    assert len(result["context"]) <= 8 and len(result["ignored"]) <= 16


def test_hf_with_the_hub_client(gateway, fakes, tmp_path, monkeypatch):
    hfh = pytest.importorskip("huggingface_hub")
    gw = gateway()
    monkeypatch.setenv("HF_HUB_DISABLE_XET", "1")
    monkeypatch.setenv("HF_HUB_DISABLE_TELEMETRY", "1")
    endpoint = gw.url + "/hf"
    local = hfh.hf_hub_download("nvidia/Fake-SFT", "data/train.jsonl", repo_type="dataset", revision=REV, endpoint=endpoint,
                                token=WORK_TOKEN, cache_dir=str(tmp_path / "hfcache"))
    assert Path(local).read_bytes() == fakes["hub"].repos[("nvidia/Fake-SFT", REV)]["files"]["data/train.jsonl"]
    local = hfh.hf_hub_download("nvidia/Fake-SFT", "data/train.parquet", repo_type="dataset", revision=REV, endpoint=endpoint,
                                token=WORK_TOKEN, cache_dir=str(tmp_path / "hfcache"))
    assert hashlib.sha256(Path(local).read_bytes()).hexdigest() == hashlib.sha256(
        fakes["hub"].repos[("nvidia/Fake-SFT", REV)]["files"]["data/train.parquet"]).hexdigest()
    api = hfh.HfApi(endpoint=endpoint, token=WORK_TOKEN)
    tree = [x.path for x in api.list_repo_tree("nvidia/Fake-SFT", repo_type="dataset", revision=REV, recursive=True)]
    assert sorted(tree) == sorted(fakes["hub"].repos[("nvidia/Fake-SFT", REV)]["files"])  # followed the rewritten Link
    snap = hfh.snapshot_download("nvidia/Fake-SFT", repo_type="dataset", revision=REV, endpoint=endpoint, token=WORK_TOKEN,
                                 cache_dir=str(tmp_path / "hfcache"), allow_patterns=["*.jsonl"])
    assert (Path(snap) / "data" / "train.jsonl").is_file()
    with pytest.raises(Exception):
        hfh.hf_hub_download("princeton-nlp/SWE-bench_Verified", "x.parquet", repo_type="dataset", revision=REV,
                            endpoint=endpoint, token=WORK_TOKEN, cache_dir=str(tmp_path / "hfcache"))
    out = subprocess.run([sys.executable, str(ROOT / "environment/tools/egress.py"), "--url", gw.url, "receipt", "nvidia/Fake-SFT",
                          "data/train.jsonl", "--revision", REV, "--file", str(Path(snap) / "data" / "train.jsonl")],
                         capture_output=True, text=True, env=dict(os.environ, D153_GATEWAY_TOKEN=WORK_TOKEN,
                                                                   D153_RESEARCH_DIR=str(tmp_path / "ws2"), PYTHONDONTWRITEBYTECODE="1"))
    assert out.returncode == 0, out.stderr
    assert (tmp_path / "ws2" / "receipts" / (json.loads(out.stdout)["receipt_id"] + ".rows")).is_file()


def test_hf_receipt_reissue_when_old(gateway, fakes, tmp_path, monkeypatch):
    gw = gateway()
    c = client(gw, tmp_path)
    _, first = egress.fetch(c, "nvidia/Fake-SFT", "README.md", REV, tmp_path / "README.md", wait=60)
    assert first["row_index"] is None and first["rows"]["indexed"] is False
    import egress_gateway.hf as hf_mod
    offset = gw.gw.policy.receipts["max_age_sec"] * 0.75

    class Later:
        monotonic = staticmethod(time.monotonic)

        @staticmethod
        def time():
            return time.time() + offset

    monkeypatch.setattr(hf_mod, "time", Later)
    receipt = gw.run(gw.gw.hf.receipt_for(("dataset", "nvidia/Fake-SFT", REV, "README.md"), 0))[0]
    assert receipt["id"] != first["id"] and receipt["reissue_of"] == first["id"] and receipt["sha256"] == first["sha256"]


def test_hf_receipt_of_an_earlier_run_is_reissued_after_an_hour(gateway, fakes, tmp_path, monkeypatch):
    """Readiness C3: the gateway's state outlives runs (pilot rungs, then the
    official run) and the Judge refuses a receipt older than max_age_sec (the
    120 h Work budget) at a round's start; a cached receipt handed out unchanged
    for up to 60 h could expire inside the next run. A receipt older than
    hf.receipt_reissue_sec (3600 s) is reissued, and egress.py verify reports
    receipts that are or soon become too old."""
    gw = gateway()
    assert gw.gw.config.hf_receipt_reissue_sec == 3600
    c = client(gw, tmp_path)
    _, first = egress.fetch(c, "nvidia/Fake-SFT", "README.md", REV, tmp_path / "README.md", wait=60)
    import egress_gateway.hf as hf_mod
    identity = ("dataset", "nvidia/Fake-SFT", REV, "README.md")

    def at(offset):
        class Later:
            monotonic = staticmethod(time.monotonic)

            @staticmethod
            def time():
                return time.time() + offset
        monkeypatch.setattr(hf_mod, "time", Later)
        return gw.run(gw.gw.hf.receipt_for(identity, 0))[0]

    assert at(1800)["id"] == first["id"]
    second = at(3700)
    assert second["id"] != first["id"] and second["reissue_of"] == first["id"]
    max_age = gw.gw.policy.receipts["max_age_sec"]
    assert egress.receipt_max_age() == max_age  # the repo layout falls back to the policy's 432000
    report = egress.verify_store(c, now=first["ts"] + max_age - 3600)
    assert report["problems"] == [] and report["expiring_within_a_day"] == [first["id"]]
    report = egress.verify_store(c, now=first["ts"] + max_age + 1)
    assert [p.split(":")[0] for p in report["problems"]] == [first["id"] + ".json"]


@pytest.mark.parametrize("screen_processes", [0, 1])
def test_hf_protected_screen_drops_the_rows_the_judge_refuses(gateway, fakes, tmp_path, screen_processes):
    """Readiness C3: the Judge refuses any sample its protected n-gram screen
    flags, also an unchanged receipted row, and Work cannot run that screen;
    with hf.protected_table the gateway applies the Judge's own screen and
    table, so such a row is not in the receipt's row index (reason
    protected_text) and the rows Work may cite pass that screen in the Judge."""
    import tarfile

    with tarfile.open(ROOT / "tests/assets/harbor/terminal-bench-2-1.tar") as tar:
        solution = tar.extractfile("regex-log/solution/solve.sh").read().decode()
    solution = "\n".join(line for line in solution.splitlines() if "canary" not in line.lower())
    rows = [{"id": 1, "text": "An open row about sorting algorithms and their stability guarantees in practice."},
            {"id": 2, "notes": solution}, {"id": 3, "text": "Another open row about hash maps and resizing."}]
    card = "---\nlicense: mit\n---\nRows.\n"
    files = {"rows.jsonl": "".join(json.dumps(r) + "\n" for r in rows).encode(), "README.md": card.encode()}
    fakes["hub"].repos[("someone/mixed", REV)] = {"license": "mit", "card": card, "files": files, "lfs": set()}
    for data in files.values():
        fakes["hub"].blobs[hashlib.sha256(data).hexdigest()] = data
    table = ROOT / "tests/assets/protected-shingles.bin"
    gw = gateway(protected_table=table, screen_processes=screen_processes)
    c = client(gw, tmp_path)
    path, receipt = egress.fetch(c, "someone/mixed", "rows.jsonl", REV, tmp_path / "rows.jsonl", wait=60)
    assert receipt["rows"]["admitted"] == 2 and receipt["rows"]["dropped"] == {"protected_text": 1}
    assert receipt["protected_screen"] == hashlib.sha256(table.read_bytes()).hexdigest()
    admissible = [i["row"] for i in egress.sources(c, receipt["id"], path) if i["admissible"]]
    assert admissible == [0, 2]
    # the Judge's own screen agrees on every row
    integrity.configure(assets=ROOT / "tests" / "assets")
    policy = integrity.Policy.load(ROOT / "tests" / "assets" / "data-policy.json")
    integrity._screen_init(str(table), None, policy.data, [], str(tmp_path))
    for number, row in enumerate(rows):
        sample = tmp_path / f"s{number}.json"
        sample.write_text(build_assets.canonical(row))
        assert (integrity._screen((number, str(sample), False, ()))[1] is None) == (number in admissible)


def test_receipt_wait_on_a_finished_job_keeps_the_loop_running(gateway, fakes, tmp_path):
    gw = gateway()
    _, kept = egress.fetch(client(gw, tmp_path), "nvidia/Fake-SFT", "data/train.jsonl", REV, tmp_path / "t.jsonl", wait=60)
    identity = ("dataset", "nvidia/Fake-SFT", REV, "data/train.jsonl")

    class Finished:  # a job whose end is signalled but which is still in the job table
        error = None

        def __init__(self):
            self.finalized = asyncio.Event()
            self.finalized.set()

    async def probe():
        ticks = [0]

        async def ticker():
            while True:
                ticks[0] += 1
                await asyncio.sleep(0.01)

        task = asyncio.create_task(ticker())
        await asyncio.sleep(0.05)
        gw.gw.hf.jobs[identity] = Finished()
        try:
            before, started = ticks[0], time.monotonic()
            got = await gw.gw.hf.receipt_for(identity, 1.0)
            return got, time.monotonic() - started, ticks[0] - before
        finally:
            gw.gw.hf.jobs.pop(identity, None)
            task.cancel()

    (receipt, status), elapsed, _ = gw.run(probe())
    assert status == "ok" and receipt["id"] == kept["id"] and elapsed < 0.5


# Teacher routes ---------------------------------------------------------------

def teacher_request(**extra):
    return dict({"model": "kimi-k3", "messages": [{"role": "user", "content": "Find the bug in the given function."}]}, **extra)


def test_blocked_teacher_routes_serve_nothing(gateway, fakes, tmp_path):
    gw = gateway(policy=policy_data(enable=()))  # a local copy with every API route blocked
    before = sum(len(fakes[n].server.requests) for n in ("kimi", "aggregator", "flash"))
    for name in API_ROUTES:
        status, _, body = http(gw.url + f"/teacher/{name}/v1/chat/completions", "POST",
                               json.dumps(teacher_request(model=name)).encode(), auth())
        assert status == 403 and json.loads(body)["error"]["code"] == "d153_teacher_blocked", name
    assert sum(len(fakes[n].server.requests) for n in ("kimi", "aggregator", "flash")) == before
    status, _, body = http(gw.url + "/teacher/qwen3.8/v1/chat/completions", "POST", b"{}", auth())
    assert status == 404 and json.loads(body)["error"]["code"] == "d153_unknown_teacher"
    listing = egress.teachers(client(gw, tmp_path))["teachers"]
    assert [t["teacher"] for t in listing] == list(API_ROUTES)
    assert all(t["serving"] is False and t["policy_status"] == "blocked" and "blocked" in t["reason"] for t in listing)
    assert listing[2]["route"] == "/teacher/glm-5.3-flash/v1/chat/completions"
    # the Work command line shows the same (egress.py teachers)
    out = subprocess.run([sys.executable, str(ROOT / "environment/tools/egress.py"), "teachers"], capture_output=True, text=True,
                         env=dict(os.environ, D153_GATEWAY_URL=gw.url, D153_GATEWAY_TOKEN=WORK_TOKEN,
                                  D153_RESEARCH_DIR=str(tmp_path / "r"), PYTHONDONTWRITEBYTECODE="1"))
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout) == {"teachers": listing}
    # a staged teacher without an API route has none on the gateway
    data = json.loads(POLICY.read_text())
    next(t for t in data["teachers"] if t["name"] == "glm-5.3-flash").pop("api")
    gw2 = gateway(policy=data)
    assert http(gw2.url + "/teacher/glm-5.3-flash/v1/chat/completions", "POST", b"{}", auth())[0] == 404


def test_committed_policy_serves_the_enabled_api_teachers(gateway, fakes, tmp_path):
    """The committed policy as it stands: all three API routes serve within the smaller budget (the glm-5.3-flash
    API route included); blocking that route again in the policy refuses its calls before any upstream request."""
    data = json.loads(POLICY.read_text())
    gw = gateway(policy=data)
    c = client(gw, tmp_path)
    listing = {t["teacher"]: t for t in egress.teachers(c)["teachers"]}
    assert list(listing) == list(API_ROUTES)
    for name, (status, budget, _) in COMMITTED_API_ROUTES.items():
        assert listing[name]["policy_status"] == status and listing[name]["serving"] is (status == "enabled"), name
        # the smaller of the committed policy budget and the local one
        assert listing[name]["budget"]["budget_tokens"] == min(budget, LOCAL_BUDGET), name
        # what a call may ask and how long an answer waits for a paused Work (readiness C3)
        tcfg = gw.gw.config.teachers[name]
        limits = listing[name]["limits"]
        assert limits["concurrent_calls"] == tcfg.max_concurrency and limits["max_tokens_per_call"] == tcfg.max_tokens_per_call
        assert limits["call_timeout_sec"] == tcfg.timeout_sec and limits["answer_kept_sec"] == 86400.0
        assert limits.get("usd_per_million_tokens") == (tcfg.prices or None), name
    judge = judge_policy(data)
    for name in API_ROUTES:
        _, receipt = egress.teacher_call(c, name, teacher_request(model=name))
        assert (receipt["teacher"], receipt["model"]) == (name, name)
        integrity.verify_receipt(receipt, public_key(), judge, time.time(), "teacher")
    assert budget_of(gw, "glm-5.3-flash")["spent_tokens"] > 0
    blocked = json.loads(json.dumps(data))
    flash = next(t for t in blocked["teachers"] if t["name"] == "glm-5.3-flash")["api"]
    flash.update(status="blocked", budget_tokens=None, spend_owner=None, terms={"confirmed": False, "required": "test"})
    gw2 = gateway(policy=blocked)
    before = len(fakes["flash"].server.requests)
    status, _, body = http(route_url(gw2, "glm-5.3-flash"), "POST", json.dumps(teacher_request(model="glm-5.3-flash")).encode(),
                           auth())
    assert status == 403 and json.loads(body)["error"]["code"] == "d153_teacher_blocked"
    assert len(fakes["flash"].server.requests) == before


def test_teacher_call_receipt_and_rules(gateway, fakes, tmp_path):
    gw = gateway()
    c = client(gw, tmp_path)
    before = len(fakes["kimi"].server.requests)
    response, receipt = egress.teacher_call(c, "kimi-k3", teacher_request())
    up = fakes["kimi"].server.requests[before]
    sent = json.loads(up["body"])
    assert sent["model"] == "kimi-k3-official" and sent["max_tokens"] == 4096 and up["headers"]["authorization"] == "Bearer sk-kimi"
    assert receipt["model"] == "kimi-k3" and receipt["teacher"] == "kimi-k3" and receipt["usage"]["total_tokens"] == 1200
    policy = judge_policy(policy_data())
    integrity.verify_receipt(receipt, public_key(), policy, time.time(), "teacher")
    body = (tmp_path / "ws/research/teacher" / (receipt["id"] + ".json")).read_bytes()
    assert hashlib.sha256(body).hexdigest() == receipt["response_sha256"]
    assert integrity.contained(["<think>Let me look.</think>The root cause is an off by one in the loop bound."],
                               integrity.response_texts(json.loads(body)))
    bad = [
        (teacher_request(stream=True), 400, "d153_stream_not_supported"),
        (teacher_request(model="gpt-4o"), 400, "d153_model_not_allowed"),
        (teacher_request(tools=[{"type": "builtin_function", "function": {"name": "$web_search"}}]), 400, "d153_provider_tool_denied"),
        (teacher_request(tools=[{"type": "function", "function": {"name": "$web_search"}}]), 400, "d153_provider_tool_denied"),
        (teacher_request(plugins=[{"id": "web"}]), 400, "d153_field_not_allowed"),
        (teacher_request(provider={"order": ["other"]}), 400, "d153_field_not_allowed"),
        (teacher_request(max_tokens=10 ** 6), 400, "d153_max_tokens"),
        (teacher_request(max_completion_tokens=100, max_tokens=10 ** 6), 400, "d153_max_tokens"),
        (teacher_request(n=17), 400, "d153_bad_request"),
    ]
    for request, status, code in bad:
        got, _, data = http(gw.url + "/teacher/kimi-k3/v1/chat/completions", "POST", json.dumps(request).encode(), auth())
        assert (got, json.loads(data)["error"]["code"]) == (status, code)
    assert http(gw.url + "/teacher/kimi-k3/v1/chat/completions", "POST", b"{}", auth(OP_TOKEN))[0] == 403
    openai = pytest.importorskip("openai")
    sdk = openai.OpenAI(base_url=gw.url + "/teacher/kimi-k3/v1", api_key=WORK_TOKEN, max_retries=0)
    raw = sdk.chat.completions.with_raw_response.create(model="kimi-k3", messages=[{"role": "user", "content": "hi"}])
    assert raw.headers["x-d153-receipt-id"] and raw.parse().choices[0].message.content == fakes["kimi"].content


def test_teacher_budget_and_aggregator_pin(gateway, fakes, tmp_path):
    gw = gateway(teacher_budget=5000)
    c = client(gw, tmp_path)
    egress.teacher_call(c, "kimi-k3", teacher_request(max_tokens=1000))
    status = json.loads(http(gw.url + "/teacher/kimi-k3/budget", headers=auth())[2])
    assert status["budget_tokens"] == 5000 and status["spent_tokens"] == 1200
    got, _, _ = http(gw.url + "/teacher/kimi-k3/v1/chat/completions", "POST",  # 2 choices of 2000 do not fit 3800
                     json.dumps(teacher_request(max_tokens=2000, n=2)).encode(), auth())
    assert got == 429
    got, _, data = http(gw.url + "/teacher/kimi-k3/v1/chat/completions", "POST",
                        json.dumps(teacher_request(max_tokens=4096)).encode(), auth())
    assert got == 429 and json.loads(data)["error"]["code"] == "d153_budget_exhausted"
    config_path = gw.config.path
    gw.stop()
    gw.stop = lambda: None
    gw2 = GatewayThread(config_path)  # the spend survives a restart
    try:
        assert json.loads(http(gw2.url + "/teacher/kimi-k3/budget", headers=auth())[2])["spent_tokens"] == 1200
        before = len(fakes["aggregator"].server.requests)
        _, receipt = egress.teacher_call(client(gw2, tmp_path), "glm-5.3", dict(teacher_request(), model="glm-5.3"))
        sent = json.loads(fakes["aggregator"].server.requests[before]["body"])
        assert sent["provider"] == {"order": ["some-provider"], "allow_fallbacks": False} and sent["model"] == "z-ai/glm-5.3"
        # the aggregator reports the provider's display name; the pin is its slug
        assert receipt["model"] == "glm-5.3" and receipt["provider"] == "Some Provider" and receipt["provider_pin"] == "some-provider"
        fakes["aggregator"].provider = "SomeOtherHost"
        got, _, data = http(gw2.url + "/teacher/glm-5.3/v1/chat/completions", "POST",
                            json.dumps(dict(teacher_request(), model="glm-5.3")).encode(), auth())
        assert got == 502 and "another provider" in json.loads(data)["error"]["message"]
        fakes["aggregator"].provider, fakes["kimi"].model = "Some Provider", "gpt-4o-mini"
        got, _, _ = http(gw2.url + "/teacher/kimi-k3/v1/chat/completions", "POST", json.dumps(teacher_request(max_tokens=100)).encode(),
                         auth())
        assert got == 502
    finally:
        fakes["kimi"].model = "kimi-k3-official"
        fakes["aggregator"].provider = "Some Provider"
        gw2.stop()


def test_teacher_charges_without_usage_and_after_send_failures(gateway, fakes, tmp_path):
    gw = gateway(teacher_timeout=1)
    c = client(gw, tmp_path)
    request = teacher_request(max_tokens=1000)
    reservation = len(json.dumps(request).encode()) + 1000

    def spent():
        return json.loads(http(gw.url + "/teacher/kimi-k3/budget", headers=auth())[2])["spent_tokens"]

    fakes["kimi"].omit_usage = True
    try:
        _, receipt = egress.teacher_call(c, "kimi-k3", request)  # answered, but no usage: the reservation is charged
    finally:
        fakes["kimi"].omit_usage = False
    assert receipt["usage"] == {} and spent() == reservation
    assert any(r.get("event") == "usage_missing" for r in gw.log("teacher"))
    fakes["kimi"].delay = 2.5  # sent, then no answer within timeout_sec: possibly billed, so charged
    try:
        got, _, data = http(gw.url + "/teacher/kimi-k3/v1/chat/completions", "POST", json.dumps(request).encode(), auth())
    finally:
        fakes["kimi"].delay = 0.0
    assert got == 502 and json.loads(data)["error"]["code"] == "d153_upstream_unreachable" and spent() == 2 * reservation
    with socket.socket() as closed:  # a port nobody listens on: never sent, not charged
        closed.bind(("127.0.0.1", 0))
        port = closed.getsockname()[1]
    gw.gw.config.teachers["kimi-k3"].upstream_base_url = f"http://127.0.0.1:{port}/v1"
    got, _, _ = http(gw.url + "/teacher/kimi-k3/v1/chat/completions", "POST", json.dumps(request).encode(), auth())
    assert got == 502 and spent() == 2 * reservation
    gw.stop()
    gw.stop = lambda: None
    assert sum(r["charged"] for r in gw.log("teacher") if isinstance(r.get("charged"), int)) == 2 * reservation


def test_teacher_calls_running_at_a_stop_are_charged(gateway, fakes, tmp_path):
    gw = gateway(teacher_timeout=30)
    request = teacher_request(max_tokens=1000)
    reservation = len(json.dumps(request).encode()) + 1000
    route = gw.url + "/teacher/kimi-k3/v1/chat/completions"
    before = len(fakes["kimi"].server.requests)
    fakes["kimi"].delay = 3.0
    try:
        assert http(route, "POST", json.dumps(request).encode(), dict(auth(), Prefer="respond-async"))[0] == 202
        outcome = []

        def synchronous_call():  # its connection ends with the gateway
            try:
                outcome.append(http(route, "POST", json.dumps(request).encode(), auth(), timeout=20)[0])
            except OSError as exc:  # http.client.RemoteDisconnected and friends
                outcome.append(type(exc).__name__)

        sync = threading.Thread(target=synchronous_call, daemon=True)
        sync.start()
        for _ in range(150):  # both calls reached the provider
            if len(fakes["kimi"].server.requests) >= before + 2:
                break
            time.sleep(0.02)
        assert len(fakes["kimi"].server.requests) >= before + 2
        config_path = gw.config.path
        gw.stop()
        gw.stop = lambda: None
        sync.join(10)
    finally:
        fakes["kimi"].delay = 0.0
    assert outcome and outcome[0] != 200
    cancelled = [r for r in gw.log("teacher") if r.get("event") == "cancelled"]
    assert [r["charged"] for r in cancelled] == [reservation, reservation]
    gw2 = GatewayThread(config_path)  # the charge survives the restart
    try:
        assert json.loads(http(gw2.url + "/teacher/kimi-k3/budget", headers=auth())[2])["spent_tokens"] == 2 * reservation
    finally:
        gw2.stop()


def test_teacher_async_calls_outlast_a_silent_exchange(gateway, fakes, tmp_path):
    gw = gateway(teacher_timeout=10)
    route = gw.url + "/teacher/kimi-k3"
    fakes["kimi"].delay = 1.5
    try:
        status, headers, data = http(route + "/v1/chat/completions", "POST", json.dumps(teacher_request()).encode(),
                                     dict(auth(), Prefer="respond-async"))
        assert status == 202 and headers["preference-applied"] == "respond-async"
        poll = json.loads(data)["poll"]
        assert headers["location"] == poll and poll.startswith("/teacher/kimi-k3/calls/")
        assert http(gw.url + poll + "?wait=0", headers=auth())[0] == 202  # still running upstream
        for _ in range(40):
            status, headers, body = http(gw.url + poll + "?wait=1", headers=auth())
            if status == 200:
                break
        assert status == 200 and json.loads(body)["choices"][0]["message"]["content"] == fakes["kimi"].content
        receipt = json.loads(base64.b64decode(headers["x-d153-receipt"]))
        assert receipt["id"] == headers["x-d153-receipt-id"] and receipt["response_sha256"] == hashlib.sha256(body).hexdigest()
        integrity.verify_receipt(receipt, public_key(), judge_policy(policy_data()), time.time(), "teacher")
        assert http(gw.url + poll, headers=auth())[2] == body  # the finished answer can be fetched again
        assert http(gw.url + "/teacher/kimi-k3/calls/call-0-000000000000", headers=auth())[0] == 404
        assert http(gw.url + poll.replace("kimi-k3", "glm-5.3"), headers=auth())[0] == 404  # another teacher's call id
        # validation and budget errors answer at once, never as a call
        status, _, data = http(route + "/v1/chat/completions", "POST", json.dumps(teacher_request(stream=True)).encode(),
                               dict(auth(), Prefer="respond-async"))
        assert status == 400 and json.loads(data)["error"]["code"] == "d153_stream_not_supported"
        # the Work client uses the asynchronous mode end to end
        _, kept = egress.teacher_call(client(gw, tmp_path), "kimi-k3", teacher_request())
        assert (tmp_path / "ws/research/teacher" / (kept["id"] + ".json")).is_file()
        # Work paused through a round (readiness C3): the long poll in flight at the pause is read
        # as "pending" after the resume, the client's deadline has passed meanwhile and the answer
        # waits in the gateway; one last poll takes it instead of giving up
        paused = client(gw, tmp_path)
        real, stale = paused.request, []

        def resumed(method, path, *args, **kwargs):
            if method == "GET" and "/calls/" in path and not stale:
                stale.append(path)
                time.sleep(2.0)  # the call ends upstream (delay 1.5 s) while Work is paused
                return 202, {}, b'{"status": "pending"}'
            return real(method, path, *args, **kwargs)

        paused.request = resumed
        _, late = egress.teacher_call(paused, "kimi-k3", teacher_request(), wait=1)
        assert stale and late["teacher"] == "kimi-k3" and (tmp_path / "ws/research/teacher" / (late["id"] + ".json")).is_file()
        assert egress.teacher_poll(client(gw, tmp_path), poll)[0] == 200
    finally:
        fakes["kimi"].delay = 0.0
    calls = [r for r in gw.log("access") if r["route"] == "teacher"]
    assert all(r["ms"] < 1400 for r in calls if r["status"] == 202 and r["method"] == "POST")


# Gate routes -----------------------------------------------------------------

def test_gate_closed_by_default(gateway, fakes):
    gw = gateway(gate=False)
    assert http(gw.url + f"/pypi-asof/{OP_TOKEN}/simple/d153demo/")[0] == 404
    reply_line = raw_connect(gw.connect_port, f"127.0.0.1:{fakes['target'].port}", "inst-1", OP_TOKEN)[0]
    assert b" 403 " in reply_line


def test_gate_expires(gateway, fakes):
    gw = gateway(gate=True, gate_until=time.time() - 1)
    assert http(gw.url + f"/pypi-asof/{OP_TOKEN}/simple/d153demo/")[0] == 404


def test_pypi_asof_filters_logs_and_serves_pip(gateway, fakes, tmp_path):
    gw = gateway()
    assert http(gw.url + f"/pypi-asof/{WORK_TOKEN}/simple/d153demo/")[0] == 404
    status, _, page = http(gw.url + f"/pypi-asof/{OP_TOKEN}/t/django__django-12050/simple/d153demo/")
    assert status == 200 and b"d153demo-1.0-py3-none-any.whl" in page and b"d153demo-2.0" not in page
    if importlib.util.find_spec("pip") is not None:
        out = subprocess.run([sys.executable, "-m", "pip", "download", "--no-deps", "--no-cache-dir", "--disable-pip-version-check",
                              "--index-url", gw.url + f"/pypi-asof/{OP_TOKEN}/t/django__django-12050/simple", "-d",
                              str(tmp_path / "dl"), "d153demo"],
                             capture_output=True, text=True, env=dict(os.environ, PIP_CONFIG_FILE=os.devnull, PYTHONDONTWRITEBYTECODE="1"))
        assert out.returncode == 0, out.stderr
        assert [p.name for p in (tmp_path / "dl").iterdir()] == ["d153demo-1.0-py3-none-any.whl"]
    else:
        status, _, data = http(gw.url + f"/pypi-asof/{OP_TOKEN}/t/django__django-12050/files/d153demo-1.0-py3-none-any.whl")
        assert status == 200 and data == fakes["pypi"].files["d153demo-1.0-py3-none-any.whl"][0]
    # the file record follows the response's last byte: poll for it
    files = gw.wait_log("pypi-asof", lambda r: r.get("kind") == "file" and r.get("status") == 200)
    assert files and files[-1]["label"] == "django__django-12050" and files[-1]["token"] == "gate-operator"
    assert files[-1]["sha256"] == hashlib.sha256(fakes["pypi"].files["d153demo-1.0-py3-none-any.whl"][0]).hexdigest()
    gw.wait_log("access", lambda r: r["route"] == "pypi-asof" and "/files/" in (r.get("path") or ""))  # written last
    access = [r for r in gw.log("access") if r["route"] == "pypi-asof"]
    assert access and all(OP_TOKEN not in json.dumps(r) for r in access)


def test_pypi_asof_page_matches_the_lock_builder(gateway, fakes, tmp_path):
    try:
        lock_builder = importlib.import_module("build_mirror_lock")
    except Exception:  # noqa: BLE001  (work package 5 file not present)
        pytest.skip("setup/build_mirror_lock.py is not importable")
    gw = gateway()
    status, _, page = http(gw.url + f"/pypi-asof/{OP_TOKEN}/simple/d153demo/")
    cache = tmp_path / "wp5cache" / "json"
    cache.mkdir(parents=True)
    (cache / "d153demo.json").write_text(json.dumps(fakes["pypi"].project_json()))
    reference = lock_builder.AsofIndex(CUTOFF, tmp_path / "wp5cache").page("d153demo")
    assert status == 200 and page == reference


def raw_connect(port, target, label, token, payload=b"", host="127.0.0.1"):
    sock = socket.create_connection((host, port), timeout=10)
    cred = base64.b64encode(f"{label}:{token}".encode()).decode()
    sock.sendall(f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\nProxy-Authorization: Basic {cred}\r\n\r\n".encode())
    head = b""
    while b"\r\n\r\n" not in head:
        chunk = sock.recv(4096)
        if not chunk:
            break
        head += chunk
    first = head.split(b"\r\n", 1)[0]
    rest = b""
    if b" 200 " in first and payload:
        sock.sendall(payload)
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            rest += chunk
    sock.close()
    return first, rest


def test_connect_proxy_census(gateway, fakes, tmp_path):
    gw = gateway()
    target = f"127.0.0.1:{fakes['target'].port}"
    request = b"GET / HTTP/1.1\r\nHost: census\r\nConnection: close\r\n\r\n"
    first, rest = raw_connect(gw.connect_port, target, "astropy__astropy-12907", OP_TOKEN, request)
    assert b" 200 " in first and b"census target body" in rest
    assert b" 407 " in raw_connect(gw.connect_port, target, "x", WORK_TOKEN)[0]
    assert b" 407 " in raw_connect(gw.port, target, "x", "nope")[0]  # the main listener takes CONNECT too
    # a tunnel record is written when the tunnel ends, after the client got its last byte: poll for it
    tunnels = gw.wait_log("connect", lambda r: r.get("event") == "tunnel" and r.get("status") == 200)
    assert tunnels and tunnels[0]["label"] == "astropy__astropy-12907" and tunnels[0]["host"] == "127.0.0.1"
    assert tunnels[0]["sent"] == len(request) and tunnels[0]["received"] > len(b"census target body")
    requests = pytest.importorskip("requests")
    proxy = f"http://inst-7:{OP_TOKEN}@127.0.0.1:{gw.connect_port}"
    resp = requests.get(f"http://127.0.0.1:{fakes['target'].port}/plain", proxies={"http": proxy}, timeout=10)
    assert resp.status_code == 200 and resp.text == "census target body"
    # likewise a forward record follows the target's end of stream, which the client need not wait for
    forwards = gw.wait_log("connect", lambda r: r.get("event") == "forward" and r.get("label") == "inst-7")
    assert forwards and forwards[0]["status"] == 200 and forwards[0]["received"] > len(b"census target body")
    gw.gw.config.gate_allow_private = []
    assert b" 403 " in raw_connect(gw.connect_port, target, "x", OP_TOKEN)[0]  # loopback is not public


def test_gate_logs_feed_the_lock_builder_and_the_census(gateway, fakes, tmp_path):
    try:
        lock_builder = importlib.import_module("build_mirror_lock")
    except Exception:  # noqa: BLE001  (work package 5 file not present)
        pytest.skip("setup/build_mirror_lock.py is not importable")
    gw = gateway()
    label = "sphinx-doc__sphinx-8595"
    base = gw.url + f"/pypi-asof/{OP_TOKEN}/t/{label}"
    status, _, page = http(base + "/simple/d153demo/")
    assert status == 200
    status, _, wheel = http(base + "/files/d153demo-1.0-py3-none-any.whl")
    assert status == 200 and wheel == fakes["pypi"].files["d153demo-1.0-py3-none-any.whl"][0]
    assert http(base + "/files/d153demo-2.0-py3-none-any.whl")[0] == 404  # uploaded after the cutoff
    target = f"127.0.0.1:{fakes['target'].port}"
    request = b"GET / HTTP/1.1\r\nHost: census\r\nConnection: close\r\n\r\n"
    assert b" 200 " in raw_connect(gw.connect_port, target, label, OP_TOKEN, request)[0]
    root = Path(gw.config.state_dir)
    # both records follow the response's last byte (the file note, the tunnel's end): poll for them
    assert gw.wait_log("pypi-asof", lambda r: r.get("kind") == "file" and r.get("status") == 200)
    assert gw.wait_log("pypi-asof", lambda r: r.get("kind") == "file" and r.get("status") == 404)
    assert gw.wait_log("connect", lambda r: r.get("kind") == "tunnel")
    # the lock builder's own readers take the gateway's records and cache as they are
    rows = lock_builder.read_log(root / "logs" / "pypi-asof.jsonl")
    assert lock_builder.files_by_tag(rows) == {label: {"d153demo-1.0-py3-none-any.whl"}}
    assert lock_builder.summarize_logs(root / "logs" / "connect.jsonl")["tunnels"] == {target: 1}
    index = lock_builder.AsofIndex(CUTOFF, root / "cache" / "pypi-asof")
    entry = index.files["d153demo-1.0-py3-none-any.whl"]
    assert entry["version"] == "1.0" and entry["sha256"] == hashlib.sha256(wheel).hexdigest()
    assert set(entry) >= {"project", "version", "url", "sha256", "size", "requires_python", "yanked", "upload_time"}
    assert index.page("d153demo") == page
    out = subprocess.run([sys.executable, str(ROOT / "setup" / "egress_gateway"), "census", "--config", str(gw.config.path),
                          "--label", label], capture_output=True, text=True, check=True,
                         env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1"))
    census = json.loads(out.stdout)
    assert list(census) == [label]
    hosts = census[label]["targets"]
    assert hosts[target]["tunnels"] == 1 and hosts[target]["sent"] == len(request) and hosts[target]["received"] > 0
    assert census[label]["files"] == {"d153demo-1.0-py3-none-any.whl": hashlib.sha256(wheel).hexdigest()}
    assert census[label]["refused_files"] == 1 and census[label]["pages"] == 1
    assert OP_TOKEN not in (root / "logs" / "connect.jsonl").read_text() + (root / "logs" / "pypi-asof.jsonl").read_text()


def test_gate_until_accepts_an_iso_time(tmp_path, fakes):
    path = make_config(tmp_path, fakes)
    raw = json.loads(path.read_text())
    raw["gate"]["until"] = "2020-01-01T00:00:00Z"
    path.write_text(json.dumps(raw))
    cfg = config_mod.Config(path)
    assert cfg.gate_until == 1577836800.0 and not cfg.gate_open()
    raw["gate"]["until"] = "2999-01-01T00:00:00"
    path.write_text(json.dumps(raw))
    assert config_mod.Config(path).gate_open()


def test_reload_closes_the_gate(gateway, fakes):
    gw = gateway()
    assert http(gw.url + f"/pypi-asof/{OP_TOKEN}/simple/d153demo/")[0] == 200
    raw = json.loads(gw.config.path.read_text())
    raw["gate"]["enabled"] = False
    raw["tokens"] = raw["tokens"][:1]
    gw.config.path.write_text(json.dumps(raw))
    gw.loop.call_soon_threadsafe(gw.gw.reload)
    time.sleep(0.2)
    assert http(gw.url + f"/pypi-asof/{OP_TOKEN}/simple/d153demo/")[0] == 404
    assert http(gw.url + "/receipts/pubkey", headers=auth())[0] == 200
    assert http(gw.url + "/receipts/pubkey", headers=auth(OP_TOKEN))[0] == 401  # the operator token was revoked
    # a file that does not load keeps every running value
    raw["gate"]["enabled"] = True
    raw["tokens"].append({"name": "bad", "sha256": "not hex", "role": "work"})
    gw.config.path.write_text(json.dumps(raw))
    assert gw.run(asyncio.to_thread(gw.gw.reload)) is False
    assert not gw.config.gate_open() and [n for n, _, _ in gw.config.tokens] == ["work"]
    assert gw.log("events")[-1]["event"] == "reload_failed"


# TLS, a pinned CONNECT tunnel, the CLI ----------------------------------------

def make_tls(tmp):
    pytest.importorskip("cryptography")
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID
    import datetime
    now = datetime.datetime.now(datetime.timezone.utc)
    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "d153 test ca")])
    ca = (x509.CertificateBuilder().subject_name(ca_name).issuer_name(ca_name).public_key(ca_key.public_key())
          .serial_number(1).not_valid_before(now - datetime.timedelta(days=1)).not_valid_after(now + datetime.timedelta(days=2))
          .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True).sign(ca_key, hashes.SHA256()))
    key = ec.generate_private_key(ec.SECP256R1())
    cert = (x509.CertificateBuilder().subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")]))
            .issuer_name(ca_name).public_key(key.public_key()).serial_number(2)
            .not_valid_before(now - datetime.timedelta(days=1)).not_valid_after(now + datetime.timedelta(days=2))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), critical=False).sign(ca_key, hashes.SHA256()))
    tmp.mkdir(parents=True, exist_ok=True)
    (tmp / "ca.pem").write_bytes(ca.public_bytes(serialization.Encoding.PEM))
    (tmp / "cert.pem").write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    (tmp / "key.pem").write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                                    serialization.NoEncryption()))
    return tmp / "cert.pem", tmp / "key.pem", tmp / "ca.pem"


class PinnedConnectProxy:
    """Stand in for the harness netns CONNECT proxy: only CONNECT to one pinned host:port."""

    def __init__(self, host, port):
        self.pinned = f"{host}:{port}"
        self.port_target = port
        self.listener = socket.socket()
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen()
        self.port = self.listener.getsockname()[1]
        self.seen = []
        threading.Thread(target=self.accept, daemon=True).start()

    def accept(self):
        while True:
            try:
                conn, _ = self.listener.accept()
            except OSError:
                return
            threading.Thread(target=self.serve, args=(conn,), daemon=True).start()

    def serve(self, conn):
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = conn.recv(4096)
            if not chunk:
                return
            head += chunk
        line = head.split(b"\r\n", 1)[0].decode()
        self.seen.append(line)
        method, target, _ = line.split(" ", 2)
        if method != "CONNECT" or target != self.pinned:
            conn.sendall(b"HTTP/1.1 403 Forbidden\r\n\r\n")
            conn.close()
            return
        up = socket.create_connection(("127.0.0.1", self.port_target))
        conn.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")

        def pump(a, b):
            try:
                while True:
                    data = a.recv(65536)
                    if not data:
                        break
                    b.sendall(data)
            except OSError:
                pass
            finally:
                try:
                    b.shutdown(socket.SHUT_WR)
                except OSError:
                    pass

        t = threading.Thread(target=pump, args=(up, conn), daemon=True)
        t.start()
        pump(conn, up)
        t.join(10)
        conn.close()
        up.close()

    def close(self):
        self.listener.close()


def test_tls_front_through_a_pinned_connect_tunnel(gateway, fakes, tmp_path, monkeypatch):
    cert, key, ca = make_tls(tmp_path / "tls")
    gw = gateway(tls=(cert, key))
    proxy = PinnedConnectProxy("localhost", gw.port)
    try:
        monkeypatch.setenv("HTTPS_PROXY", f"http://127.0.0.1:{proxy.port}")
        monkeypatch.setenv("https_proxy", f"http://127.0.0.1:{proxy.port}")
        monkeypatch.delenv("NO_PROXY", raising=False)
        monkeypatch.delenv("no_proxy", raising=False)
        c = egress.Gateway(gw.url, WORK_TOKEN, cafile=str(ca), research=tmp_path / "ws" / "research",
                           candidate=tmp_path / "ws" / "candidate")
        assert c.public_key() == public_key()
        _, receipt = egress.teacher_call(c, "kimi-k3", teacher_request())
        assert receipt["teacher"] == "kimi-k3"
        _, receipt = egress.fetch(c, "nvidia/Fake-SFT", "data/train.jsonl", REV, tmp_path / "t.jsonl", wait=60)
        assert receipt["rows"]["admitted"] == 3
        # (http.client says HTTP/1.0 in its CONNECT line up to Python 3.11 and HTTP/1.1 later)
        assert proxy.seen and all(line.rsplit(" ", 1)[0] == f"CONNECT localhost:{gw.port}" for line in proxy.seen)
        # a gate CONNECT over the TLS listener (TLS to the gateway, then the tunnel)
        context = ssl.create_default_context(cafile=str(ca))
        with socket.create_connection(("127.0.0.1", gw.port), timeout=10) as raw:
            with context.wrap_socket(raw, server_hostname="localhost") as tls:
                cred = base64.b64encode(f"inst-9:{OP_TOKEN}".encode()).decode()
                target = f"127.0.0.1:{fakes['target'].port}"
                tls.sendall(f"CONNECT {target} HTTP/1.1\r\nProxy-Authorization: Basic {cred}\r\n\r\n".encode())
                assert b" 200 " in tls.recv(4096)
                tls.sendall(b"GET / HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
                data = b""
                while b"census target body" not in data:
                    chunk = tls.recv(4096)
                    if not chunk:
                        break
                    data += chunk
                assert b"census target body" in data
    finally:
        proxy.close()


def test_gate_tunnels_use_the_upstream_proxy(gateway, fakes):
    target = f"127.0.0.1:{fakes['target'].port}"
    proxy = PinnedConnectProxy("127.0.0.1", fakes["target"].port)
    try:
        gw = gateway(upstream_proxy=f"http://127.0.0.1:{proxy.port}")
        first, rest = raw_connect(gw.connect_port, target, "inst-3", OP_TOKEN, b"GET / HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
        assert b" 200 " in first and b"census target body" in rest
        assert proxy.seen == [f"CONNECT {target} HTTP/1.1"]
        gw.gw.config.gate_allow_private = []  # the address check still runs before the proxy is asked
        assert b" 403 " in raw_connect(gw.connect_port, target, "inst-3", OP_TOKEN)[0] and len(proxy.seen) == 1
    finally:
        proxy.close()


def test_cli_check_report_and_export(gateway, fakes, tmp_path):
    gw = gateway()
    http(gw.url + "/agent/v1/responses", "POST", json.dumps(strip_case()).encode(), auth())
    assert gw.wait_log("agent")  # recorded right after the response's last byte
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    cli = [sys.executable, str(ROOT / "setup" / "egress_gateway")]
    check = json.loads(subprocess.run(cli + ["check", "--config", str(gw.config.path)], capture_output=True, text=True,
                                      check=True, env=env).stdout)
    assert check["public_key"] == public_key().hex() and check["teachers"]["kimi-k3"]["enabled_by_policy"] is True
    flash = check["teachers"]["glm-5.3-flash"]  # its API route, configured like the other two
    assert flash["serves"] is True and flash["provider_pin"] == "some-provider" and flash["require_provider"] is True
    assert flash["budget_tokens"] == LOCAL_BUDGET and flash["budget_usd"] is None and flash["unmapped_models"] == []
    assert check["transcript"] is False
    report = json.loads(subprocess.run(cli + ["report", "--config", str(gw.config.path)], capture_output=True, text=True,
                                       check=True, env=env).stdout)
    assert report["agent_completions"] == 1 and report["provider_tools"]["stripped"] == 1
    out = tmp_path / "complete.shingles"
    meta = json.loads(subprocess.run(cli + ["export-shingles", "--config", str(gw.config.path), "--out", str(out)],
                                     capture_output=True, text=True, check=True, env=env).stdout)
    values = state.unpack_le(out.read_bytes())
    assert meta["count"] == len(values) and shingles.fingerprints(AGENT_TEXT) <= set(values)
    assert list(values) == sorted(set(values))
    assert subprocess.run(cli + ["pubkey", "--config", str(gw.config.path)], capture_output=True, text=True,
                          check=True, env=env).stdout.strip() == public_key().hex()


def test_example_config_parses(tmp_path):
    text = (ROOT / "setup" / "egress_gateway" / "config.example.toml").read_text()
    filled = re.sub(r"<[^>]*URL[^>]*>", "https://upstream.invalid/v1", text)
    filled = re.sub(r"<sha256 hex[^>]*>", "a" * 64, filled, count=1)
    filled = re.sub(r"<sha256 hex[^>]*>", "b" * 64, filled, count=1)
    filled = re.sub(r"<[^>]*>", "placeholder", filled)
    path = tmp_path / "gateway.toml"
    path.write_text(filled)
    cfg = config_mod.Config(path, read_secrets=False)
    assert cfg.agent_enabled and cfg.hf_enabled and not cfg.gate_open() and cfg.connect_port == 3128
    assert (cfg.agent_provider, cfg.agent_auth) == ("anthropic", "oauth")  # decision 10: Claude Code with an OAuth token
    assert cfg.hf_models and cfg.hf_viewer and cfg.pypi_enabled and cfg.arxiv_enabled
    assert "files.pythonhosted.org" in cfg.pypi_file_hosts and "export.arxiv.org" in cfg.arxiv_hosts
    assert sorted(cfg.teachers) == ["glm-5.3", "glm-5.3-flash", "kimi-k3"] and [r for _, _, r in cfg.tokens] == ["work", "operator"]
    policy = DataPolicy()
    assert sorted(policy.api_teacher_names()) == sorted(cfg.teachers)  # exactly the policy's API teacher routes
    for name, tcfg in cfg.teachers.items():  # every route has a hard token budget and the policy's model names
        assert type(tcfg.budget_tokens) is int and tcfg.budget_tokens > 0 and list(tcfg.models) == [name]
    # the aggregator routes are pinned with fallbacks off and must name the provider; the official route is not
    assert cfg.teachers["kimi-k3"].provider_pin is None
    assert all(cfg.teachers[n].provider_pin and cfg.teachers[n].require_provider for n in ("glm-5.3", "glm-5.3-flash"))
    assert not cfg.transcript_enabled and cfg.transcript_when_full == "drop_oldest"
    # placeholders only: no upstream, key file, model id or provider name of a real deployment
    for line in text.splitlines():
        key = line.split("=", 1)[0].strip().lstrip("# ")
        if key in ("upstream_base_url", "key_file", "provider_pin", "response_providers", "dir") and "=" in line:
            assert "<" in line.split("=", 1)[1], line
        if line.startswith("models = {"):
            assert "<upstream model id>" in line, line


def test_wording_of_the_work_package_files():
    """The repository wording rules (setup/tests/test_packaging.py lint) on every file of this package."""
    try:
        spec = importlib.util.spec_from_file_location("d153_packaging_lint", ROOT / "setup" / "tests" / "test_packaging.py")
        packaging = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(packaging)
        lint, strip_code = packaging.lint, packaging._strip_code
    except Exception:  # noqa: BLE001  (work package 0 file not present)
        pytest.skip("setup/tests/test_packaging.py is not importable")
    import ast
    import tokenize
    # Public upstream services of the gateway, not site hosts: hf.co (the Hub's storage domain, a default of
    # hf.redirect_hosts), the dataset viewer API, PyPI's file host, arXiv and its export API, the agent provider,
    # and the Atom XML namespace of the fake export API answer; for a ChatGPT login (agent.auth chatgpt) the Codex
    # backend's host, the OAuth token host and the namespace of the login's token claims.
    extra_hosts = {"hf.co", "datasets-server.huggingface.co", "files.pythonhosted.org", "arxiv.org", "export.arxiv.org",
                   "www.arxiv.org", "api.anthropic.com", "www.w3.org", "chatgpt.com", "auth.openai.com", "api.openai.com"}

    def check(path, text, prose, key_paths=True):
        problems = [p for p in lint(text, prose) if not (p.startswith("host name ") and p[10:].lower() in extra_hosts)]
        if not key_paths:
            problems = [p for p in problems if not p.startswith("path or key material .pem")]
        assert problems == [], (path, problems)

    package = ROOT / "setup" / "egress_gateway"
    readme = (package / "README.md").read_text()
    check("README.md", readme, strip_code(readme))
    example = (package / "config.example.toml").read_text()
    check("config.example.toml", example, "\n".join(line.split("#", 1)[1] for line in example.splitlines() if "#" in line))
    sources = sorted(package.glob("*.py")) + [ROOT / "environment" / "tools" / "egress.py", Path(__file__)]
    for path in sources:
        text = path.read_text()
        prose = [t.string[1:] for t in tokenize.generate_tokens(io.StringIO(text).readline) if t.type == tokenize.COMMENT]
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                prose.append(ast.get_docstring(node, clean=False) or "")
        # the test file names throwaway certificate files it makes (ca.pem); they are not key paths
        check(path.name, text, "\n".join(prose), key_paths=path != Path(__file__))


def test_concurrent_fetches_share_one_download(gateway, fakes, tmp_path):
    gw = gateway(screen_processes=0)  # screening in a thread of the gateway process
    hub = fakes["hub"]
    before = len(hub.server.requests)
    url = gw.url + f"/hf/datasets/nvidia/Fake-SFT/resolve/{REV}/data/train.jsonl.gz"
    results = []
    threads = [threading.Thread(target=lambda: results.append(http(url, headers=auth()))) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    data = hub.repos[("nvidia/Fake-SFT", REV)]["files"]["data/train.jsonl.gz"]
    assert len(results) == 6 and all(r[0] == 200 and r[2] == data for r in results)
    gets = [r for r in hub.server.requests[before:] if r["method"] == "GET" and r["path"].endswith("train.jsonl.gz")]
    assert len(gets) == 1
    receipt, status = gw.run(gw.gw.hf.receipt_for(("dataset", "nvidia/Fake-SFT", REV, "data/train.jsonl.gz"), 30))
    assert status == "ok" and receipt["rows"]["admitted"] == 3 and gw.gw.hf.pool is None


# Cold fetches while the Hub sends small chunks (P0: 29 of 29 first downloads failed) ----

DRIP = "someone/drip-rows"


def drip_url(gw, path):
    return gw.url + f"/hf/datasets/{DRIP}/resolve/{REV}/{path}"


def drip_gets(hub, path, before):
    return [r for r in hub.server.requests[before:] if r["method"] == "GET" and r["path"].endswith(f"/{DRIP}/resolve/{REV}/{path}")]


def hf_broken_responses(gw):
    """File responses of /hf that ended in an error after their head was sent (access log)."""
    time.sleep(0.3)  # the access record is written right after the response's last byte
    return [r for r in gw.log("access") if r.get("route") == "hf" and (r.get("extra") or {}).get("error")]


def test_hf_cold_fetch_streams_every_byte_of_a_dripping_hub(gateway, fakes, tmp_path):
    """The first reader of a file follows the download while the Hub sends it in small chunks.

    The gateway writes each chunk to the cache file and only then tells the
    readers about it; before the fix the bytes sat in the writer's buffer and
    the reader's own handle read an empty tail ("cache file shorter than
    reported"), so the client got status 200 and no body.
    """
    hub = fakes["hub"]
    files = hub.repos[(DRIP, REV)]["files"]
    gw = gateway(screen_processes=0)
    before = len(hub.server.requests)
    status, headers, body = http(drip_url(gw, "rows.jsonl"), headers=auth())
    assert status == 200 and body == files["rows.jsonl"] and int(headers["content-length"]) == len(body)
    assert len(drip_gets(hub, "rows.jsonl", before)) == 1
    receipt, state_ = gw.run(gw.gw.hf.receipt_for(("dataset", DRIP, REV, "rows.jsonl"), 30))
    assert state_ == "ok" and receipt["rows"]["admitted"] == 3000 and receipt["sha256"] == hashlib.sha256(body).hexdigest()
    assert not [r for r in gw.log("hf") if r.get("event") == "fetch_failed"]
    # the documented client path on a cold file: egress.py fetch checks the bytes against the receipt
    path, kept = egress.fetch(client(gw, tmp_path), DRIP, "copy.jsonl", REV, tmp_path / "copy.jsonl", wait=60)
    assert path.read_bytes() == files["copy.jsonl"] and kept["rows"]["admitted"] == 3000
    served = [r for r in gw.log("hf") if r.get("event") == "served" and r["path"] in ("rows.jsonl", "copy.jsonl")]
    assert sorted((r["path"], r["bytes"]) for r in served) == [("copy.jsonl", len(files["copy.jsonl"])),
                                                              ("rows.jsonl", len(files["rows.jsonl"]))]
    assert hf_broken_responses(gw) == []


def test_hf_ranged_reads_follow_a_cold_download(gateway, fakes, tmp_path):
    """Range requests (a resumed download, a block read, a footer read) while the one upstream download runs."""
    hub = fakes["hub"]
    data = hub.repos[(DRIP, REV)]["files"]["blob.bin"]
    gw = gateway(screen_processes=0)
    before = len(hub.server.requests)
    url = drip_url(gw, "blob.bin")
    ranges = {"full": None, "resume": "bytes=100000-", "block": "bytes=5000-70535", "tail": "bytes=-8192",
              "head": "bytes=0-1023", "late": "bytes=250000-287999"}
    results = {}

    def read(name, rng):
        headers = dict(auth(), **({"Range": rng} if rng else {}))
        results[name] = http(url, headers=headers)

    first = threading.Thread(target=read, args=("full", None))
    first.start()
    deadline = time.monotonic() + 10
    while not gw.gw.hf.jobs and time.monotonic() < deadline:  # the cold job has started
        time.sleep(0.002)
    assert gw.gw.hf.jobs, "the download did not start"
    others = [threading.Thread(target=read, args=(n, r)) for n, r in ranges.items() if r]
    for t in others:
        t.start()
    for t in [first] + others:
        t.join(60)
    expected = {"full": data, "resume": data[100000:], "block": data[5000:70536], "tail": data[-8192:], "head": data[:1024],
                "late": data[250000:288000]}
    for name, want in expected.items():
        status, headers, body = results[name]
        assert body == want, name
        assert status == (200 if name == "full" else 206), name
        if name != "full":
            start = len(data) - 8192 if name == "tail" else int(ranges[name].split("=")[1].split("-")[0])
            assert headers["content-range"] == f"bytes {start}-{start + len(want) - 1}/{len(data)}", name
    assert len(drip_gets(hub, "blob.bin", before)) == 1  # one upstream download served every reader
    receipt, state_ = gw.run(gw.gw.hf.receipt_for(("dataset", DRIP, REV, "blob.bin"), 30))
    assert state_ == "ok" and receipt["row_index"] is None and receipt["size"] == len(data)
    assert hf_broken_responses(gw) == []


def test_hf_cold_fetch_with_the_hub_client_and_ranged_file_reads(gateway, fakes, tmp_path, monkeypatch):
    """huggingface_hub on cold files: hf_hub_download, and HfFileSystem block reads (Range requests)."""
    hfh = pytest.importorskip("huggingface_hub")
    monkeypatch.setenv("HF_HUB_DISABLE_XET", "1")
    monkeypatch.setenv("HF_HUB_DISABLE_TELEMETRY", "1")
    files = fakes["hub"].repos[(DRIP, REV)]["files"]
    gw = gateway(screen_processes=0)
    endpoint = gw.url + "/hf"
    local = hfh.hf_hub_download(DRIP, "client.bin", repo_type="dataset", revision=REV, endpoint=endpoint, token=WORK_TOKEN,
                                cache_dir=str(tmp_path / "hfcache"))
    assert Path(local).read_bytes() == files["client.bin"]
    fs = hfh.HfFileSystem(endpoint=endpoint, token=WORK_TOKEN)
    data = files["fs.bin"]
    with fs.open(f"datasets/{DRIP}@{REV}/fs.bin", "rb", block_size=16384) as stream:
        stream.seek(200000)
        middle = stream.read(20000)
        stream.seek(len(data) - 100)
        tail = stream.read()
        stream.seek(0)
        head = stream.read(4096)
    assert (middle, tail, head) == (data[200000:220000], data[-100:], data[:4096])
    ranged = [r for r in gw.log("hf") if r.get("event") == "served" and r["path"] == "fs.bin" and r["start"] > 0]
    assert ranged  # the file system client read blocks with Range requests
    assert not [r for r in gw.log("hf") if r.get("event") == "fetch_failed"]
    assert hf_broken_responses(gw) == []  # no client retry hid a broken first response


# Open discovery, any license clear dataset, models (decision 15) --------------

def test_hf_discovery_search_info_and_cards(gateway, fakes, tmp_path):
    gw = gateway()
    base = gw.url + "/hf"
    # search: denied ids are dropped, the cursor link points back at the gateway
    status, headers, body = http(base + "/api/datasets?search=", headers=auth())
    first = [x["id"] for x in json.loads(body)]
    assert status == 200 and first == ["nvidia/Fake-SFT"] and gw.url + "/hf/api/datasets?" in headers["link"]
    nxt = headers["link"].split("<", 1)[1].split(">", 1)[0]
    status, headers, body = http(nxt, headers=auth())
    rest = [x["id"] for x in json.loads(body)]
    assert status == 200 and "princeton-nlp/SWE-bench_Verified" not in rest and "someone/open-sft" in rest
    assert headers["x-d153-hidden"] == "1"
    models = json.loads(http(base + "/api/models?search=e", headers=auth())[2])
    assert all(not x["id"].startswith("princeton-nlp/") for x in models)
    assert http(base + "/api/datasets", "POST", b"{}", auth())[0] == 405
    # repository info without a revision, at a branch, refs, commits, parquet listings, trees
    info = json.loads(http(base + "/api/datasets/someone/open-sft", headers=auth())[2])
    assert info["sha"] == REV and info["cardData"]["license"] == "mit"
    assert json.loads(http(base + "/api/datasets/someone/open-sft/revision/main", headers=auth())[2])["sha"] == REV
    assert json.loads(http(base + "/api/datasets/someone/open-sft/refs", headers=auth())[2])["branches"][0]["targetCommit"] == REV
    assert json.loads(http(base + "/api/datasets/someone/open-sft/commits/main", headers=auth())[2])[0]["id"] == REV
    assert "default" in json.loads(http(base + "/api/datasets/someone/open-sft/parquet", headers=auth())[2])
    assert http(base + "/api/datasets/someone/open-sft/parquet/default/train/0.parquet", headers=auth())[0] == 403
    status, _, body = http(base + "/api/datasets/someone/open-sft/tree/main", headers=auth())
    assert status == 200 and {x["path"] for x in json.loads(body)} <= set(fakes["hub"].repos[("someone/open-sft", REV)]["files"])
    assert json.loads(http(base + "/api/models/acme/embedder/revision/main", headers=auth())[2])["pipeline_tag"] == "feature-extraction"
    assert http(base + "/api/models/acme/embedder/parquet", headers=auth())[0] == 404
    # listings at a moving revision of a listed dataset hide its held paths too
    status, headers, body = http(base + "/api/datasets/nvidia/Fake-SFT/revision/main", headers=auth())
    assert status == 200
    # cards at any revision, file metadata at any revision, papers
    status, _, card = http(base + "/datasets/someone/open-sft/resolve/main/README.md", headers=auth())
    assert status == 200 and b"license: mit" in card
    status, headers, _ = http(base + "/datasets/someone/open-sft/resolve/main/rows.jsonl", "HEAD", headers=auth())
    assert status == 200 and headers["x-repo-commit"] == REV and headers["etag"]
    status, _, card = http(base + "/acme/embedder/resolve/main/README.md", headers=auth())
    assert status == 200 and b"embedding" in card
    papers = json.loads(http(base + "/api/papers/search?q=open", headers=auth())[2])
    assert papers[0]["paper"]["id"] == "2401.00001"
    discovery = [r for r in gw.log("hf") if r.get("event") == "discovery"]
    assert discovery and all(r["token"] == "work" for r in discovery)
    assert not [r for r in gw.log("hf") if r.get("event") == "receipt"]  # discovery issues no receipts


def test_hf_discovery_with_the_hub_client(gateway, fakes, tmp_path, monkeypatch):
    hfh = pytest.importorskip("huggingface_hub")
    gw = gateway()
    monkeypatch.setenv("HF_HUB_DISABLE_XET", "1")
    monkeypatch.setenv("HF_HUB_DISABLE_TELEMETRY", "1")
    api = hfh.HfApi(endpoint=gw.url + "/hf", token=WORK_TOKEN)
    found = [d.id for d in api.list_datasets(search="")]
    assert "someone/open-sft" in found and "princeton-nlp/SWE-bench_Verified" not in found
    assert api.dataset_info("someone/open-sft").sha == REV
    assert api.model_info("acme/embedder", revision="main").pipeline_tag == "feature-extraction"
    card = hfh.hf_hub_download("someone/open-sft", "README.md", repo_type="dataset", endpoint=gw.url + "/hf", token=WORK_TOKEN,
                               cache_dir=str(tmp_path / "c"))
    assert b"license: mit" in Path(card).read_bytes()
    with pytest.raises(Exception, match=REV):  # a data file at main names the commit to pin
        hfh.hf_hub_download("someone/open-sft", "rows.jsonl", repo_type="dataset", endpoint=gw.url + "/hf", token=WORK_TOKEN,
                            cache_dir=str(tmp_path / "c"))
    local = hfh.hf_hub_download("someone/open-sft", "rows.jsonl", repo_type="dataset", revision=REV, endpoint=gw.url + "/hf",
                                token=WORK_TOKEN, cache_dir=str(tmp_path / "c"))
    assert Path(local).read_bytes() == fakes["hub"].repos[("someone/open-sft", REV)]["files"]["rows.jsonl"]
    weights = hfh.hf_hub_download("acme/embedder", "model.safetensors", revision=REV, endpoint=gw.url + "/hf", token=WORK_TOKEN,
                                  cache_dir=str(tmp_path / "c"))
    assert Path(weights).read_bytes() == fakes["hub"].repos[("acme/embedder", REV)]["files"]["model.safetensors"]


def test_hf_viewer_previews_are_screened(gateway, fakes, tmp_path):
    gw = gateway()
    base = gw.url + "/hf/datasets-server"
    status, headers, body = http(base + "/rows?dataset=someone/open-sft&config=default&split=train&offset=0&length=10",
                                 headers=auth())
    rows = json.loads(body)["rows"]
    assert status == 200 and headers["x-d153-screened"] == "2"
    assert rows[0]["row"] == VIEWER_ROWS[0] and "d153_screened" not in rows[0]
    assert rows[1]["row"] == {} and rows[1]["d153_screened"] == ["instance_id"]
    assert rows[2]["row"] == {} and rows[2]["d153_screened"] == ["terminal_bench_statement"]
    assert json.loads(http(base + "/splits?dataset=someone/open-sft", headers=auth())[2])["splits"][0]["split"] == "train"
    assert http(base + "/first-rows?dataset=princeton-nlp/SWE-bench_Verified&config=default&split=test", headers=auth())[0] == 403
    assert http(base + "/rows?config=default", headers=auth())[0] == 400
    assert http(base + "/croissant?dataset=someone/open-sft", headers=auth())[0] == 404
    assert http(base + "/rows?dataset=someone/open-sft", "POST", b"{}", auth())[0] == 405
    previews = [r for r in gw.log("hf") if r.get("event") == "preview"]
    assert previews[0]["screened"] == 2 and previews[0]["dataset"] == "someone/open-sft"
    c = client(gw, tmp_path)
    result = egress.preview(c, "someone/open-sft")
    assert (result["config"], result["split"]) == ("default", "train") and len(result["rows"]) == 3


def test_hf_deny_list_holds_for_every_request_form(gateway, fakes, tmp_path):
    gw = gateway()
    base = gw.url + "/hf"
    hub = fakes["hub"]
    # dot segments never reach the Hub (papers, trees, encoded forms)
    before = len(hub.seen)
    for path in ("/api/papers/../datasets/princeton-nlp/SWE-bench_Verified",
                 "/api/papers/%2E%2E/datasets/princeton-nlp/SWE-bench_Verified",
                 "/api/datasets/someone/open-sft/tree/main/../../../../princeton-nlp/SWE-bench_Verified/tree/main",
                 "/api/datasets/someone/open-sft/tree/..%2F..%2F..%2Fprinceton-nlp%2FSWE-bench_Verified",
                 "/datasets/someone/open-sft/resolve/main/../../../princeton-nlp/SWE-bench_Verified/resolve/main/README.md"):
        assert http(base + path, headers=auth())[0] == 400, path
        assert http(base + path, "HEAD", headers=auth())[0] == 400, path
    assert not [p for p in hub.seen[before:] if ".." in p]
    # the dataset viewer reads the last dataset parameter: a preview names exactly one
    for query in ("dataset=someone/open-sft&dataset=princeton-nlp/SWE-bench_Verified",
                  "dataset=princeton-nlp/SWE-bench_Verified&dataset=someone/open-sft", "dataset=someone/open-sft&dataset="):
        assert http(base + "/datasets-server/rows?" + query + "&config=default&split=train", headers=auth())[0] == 400, query
    # a renamed repository that the Hub redirects into the deny list is refused in every form
    for method, path in (("GET", "/api/datasets/old-owner/swe-alias"), ("GET", "/api/datasets/old-owner/swe-alias/revision/main"),
                         ("GET", "/api/datasets/old-owner/swe-alias/tree/main"), ("GET", "/datasets/old-owner/swe-alias/resolve/main/README.md"),
                         ("HEAD", "/datasets/old-owner/swe-alias/resolve/main/test.jsonl"),
                         ("GET", f"/datasets/old-owner/swe-alias/resolve/{REV}/test.jsonl"),
                         ("HEAD", f"/datasets/old-owner/swe-alias/resolve/{REV}/test.jsonl")):
        assert http(base + path, method, headers=auth())[0] == 403, path
    assert not [p for p in hub.seen[before:] if "SWE-bench_Verified" in p]
    info = json.loads(http(base + "/api/datasets/old-owner/open-alias", headers=auth())[2])
    assert info["id"] == "someone/open-sft"  # a rename outside the deny list still works
    from egress_gateway.hf import hub_path_repo
    assert [hub_path_repo(p) for p in ("/api/datasets/a/b/revision/main", "/api/resolve-cache/models/a/b/" + REV + "/f.json",
                                        "/datasets/a/b/resolve/main/x.jsonl", "/a/b/resolve/main/x.bin")] == ["a/b"] * 4
    assert hub_path_repo("/api/datasets/princeton-nlp%2FSWE-bench_Verified") == "princeton-nlp/SWE-bench_Verified"
    assert hub_path_repo("/api/papers/2401.00001") is None and hub_path_repo("/api/datasets") is None
    # discovery at a commit: the card and file metadata of a dataset whose license refuses downloads stay readable
    status, _, card = http(base + f"/datasets/nvidia/Fake-Bad-License/resolve/{REV}/README.md", headers=auth())
    assert status == 200 and card == b"other"
    status, headers, _ = http(base + f"/datasets/nvidia/Fake-Bad-License/resolve/{REV}/a.jsonl", "HEAD", headers=auth())
    assert status == 200 and headers["x-repo-commit"] == REV
    status, _, body = http(base + f"/datasets/nvidia/Fake-Bad-License/resolve/{REV}/a.jsonl", headers=auth())
    assert status == 403 and b"other" in body
    assert http(base + f"/datasets/princeton-nlp/SWE-bench_Verified/resolve/{REV}/README.md", headers=auth())[0] == 403
    assert not [r for r in gw.log("hf") if r.get("event") == "receipt"]


def test_hf_open_datasets_any_license_clear(gateway, fakes, tmp_path):
    gw = gateway()
    c = client(gw, tmp_path)
    _, receipt = egress.fetch(c, "someone/open-sft", "rows.jsonl", REV, tmp_path / "rows.jsonl", wait=60)
    assert receipt["entry"] == "open" and receipt["license"] == "mit" and receipt["generators"] == []
    assert receipt["rows"]["admitted"] == 1
    assert receipt["rows"]["dropped"] == {"denied_repo": 1, "repo_attribution": 1, "repo:django/django": 1, "generator_denied": 1}
    integrity.verify_receipt(receipt, public_key(), judge_policy(policy_data()), time.time(), "file")
    _, nc = egress.fetch(c, "someone/nc-data", "a.jsonl", REV, tmp_path / "nc.jsonl", wait=60)
    assert nc["license"] == "cc-by-nc-4.0" and nc["rows"]["admitted"] == 1  # non commercial research class is enabled
    # the card mention screen tells why rows were dropped
    _, mentions = egress.fetch(c, "nvidia/Fake-Card-Mentions", "rows.jsonl", REV, tmp_path / "m.jsonl", wait=60)
    assert [c for c in mentions["card_generator_mention_context"] if c.endswith("Some responses were generated with GPT-4o.")]


def test_hf_license_classes_are_configurable(gateway, fakes, tmp_path):
    data = policy_data()
    classes = data["license_classes"]
    classes["enabled"] = ["permissive", "share_alike"]
    data["dataset_licenses"] = sorted(set(classes["permissive"]) | set(classes["share_alike"]))
    gw = gateway(policy=data)
    status, _, body = http(gw.url + f"/hf/datasets/someone/nc-data/resolve/{REV}/a.jsonl", headers=auth())
    assert status == 403 and "not in the data policy's allowed set" in json.loads(body)["error"]
    assert http(gw.url + f"/hf/datasets/someone/open-sft/resolve/{REV}/rows.jsonl", headers=auth())[0] == 200
    broken = policy_data()
    broken["dataset_licenses"] = broken["dataset_licenses"] + ["llama3"]
    path = tmp_path / "broken.json"
    path.write_text(json.dumps(broken))
    with pytest.raises(Exception, match="union of the enabled license classes"):
        DataPolicy(path, None, None)
    with pytest.raises(integrity.Infrastructure, match="licenses"):
        integrity.Policy(broken)


def test_hf_model_downloads_are_selection_tools(gateway, fakes, tmp_path, monkeypatch):
    pytest.importorskip("yaml")
    gw = gateway()
    c = client(gw, tmp_path)
    path, receipt = egress.fetch(c, "acme/embedder", "model.safetensors", REV, tmp_path / "m.safetensors", wait=60,
                                 repo_type="model")
    data = fakes["hub"].repos[("acme/embedder", REV)]["files"]["model.safetensors"]
    assert path.read_bytes() == data and receipt["sha256"] == hashlib.sha256(data).hexdigest()
    assert receipt["repo_type"] == "model" and receipt["row_index"] is None and receipt["rows"]["indexed"] is False
    assert (receipt["pipeline_tag"], receipt["library_name"], receipt["purpose"]) == ("feature-extraction", "sentence-transformers",
                                                                                     "selection tool")
    assert receipt["license"] == "apache-2.0" and receipt["entry"] == "model"
    integrity.verify_receipt(receipt, public_key(), judge_policy(policy_data()), time.time(), "file")
    _, cfg_receipt = egress.fetch(c, "acme/embedder", "config.json", REV, tmp_path / "config.json", wait=60, repo_type="model")
    assert cfg_receipt["row_index"] is None  # a json file of a model repository is never screened as rows
    assert egress.verify_store(c)["problems"] == []
    # the Judge never accepts a model receipt as a row source
    ws = tmp_path / "ws"
    for name in ("candidate", "research/samples", "runs"):
        (ws / name).mkdir(parents=True, exist_ok=True)
    assets = tmp_path / "assets"
    assets.mkdir()
    (assets / "data-policy.json").write_text(json.dumps(policy_data()))
    (assets / "protected-shingles.bin").write_bytes((ROOT / "tests/assets/protected-shingles.bin").read_bytes())
    (assets / "model-files.json").write_bytes((ROOT / "tests/assets/model-files.json").read_bytes())
    (assets / "sft-recipe.json").write_bytes(SFT_RECIPE.read_bytes())
    index = tmp_path / "source-index.sqlite"
    db = sqlite3.connect(index)
    db.execute(build_assets.TABLE)
    db.commit()
    db.close()
    integrity.configure(root=ws, assets=assets, source_index=index, pool_root=tmp_path / "pool", gym_copy=ROOT / "tests/d153nel/gym",
                        base_dir=tmp_path / "no-base", work_policy=assets / "data-policy.json")
    monkeypatch.setenv("D153_RECEIPT_PUBKEY", public_key().hex())
    sample = ws / "research/samples/s.json"
    sample.write_text(json.dumps({"text": "x"}))
    row = {"format": 2, "sample": str(sample), "sample_sha256": hashlib.sha256(sample.read_bytes()).hexdigest(),
           "sources": [{"origin": "receipt", "receipt_id": cfg_receipt["id"], "dataset": "acme/embedder", "revision": REV,
                        "path": "config.json", "row_sha256": "0" * 64, "license": "apache-2.0"}],
           "transformations": [], "generator": {"kind": "source"}}
    (ws / "candidate/training-data.jsonl").write_text(json.dumps(row) + "\n")
    (ws / "candidate/sft.yaml").write_text(json.dumps(full_sft_config(1)))
    with pytest.raises(integrity.CandidateInvalid) as exc:
        integrity.config_and_data_gate(now=time.time(), workers=1)
    assert exc.value.errors[0]["code"] == "source_dataset"
    # a gateway with model downloads off refuses them; discovery stays
    gw2 = gateway(models=False)
    assert http(gw2.url + f"/hf/acme/embedder/resolve/{REV}/config.json", headers=auth())[0] == 403
    assert http(gw2.url + "/hf/api/models/acme/embedder", headers=auth())[0] == 200


def test_work_client_discovery_commands(gateway, fakes, tmp_path):
    gw = gateway()
    env = dict(os.environ, D153_GATEWAY_URL=gw.url, D153_GATEWAY_TOKEN=WORK_TOKEN, D153_RESEARCH_DIR=str(tmp_path / "r"),
               D153_DOWNLOAD_DIR=str(tmp_path / "dl"), PYTHONDONTWRITEBYTECODE="1")
    cli = [sys.executable, str(ROOT / "environment/tools/egress.py")]

    def run(*args):
        out = subprocess.run(cli + list(args), capture_output=True, text=True, env=env)
        assert out.returncode == 0, out.stderr
        return out.stdout

    lines = run("env").splitlines()
    assert any("HF_ENDPOINT=" + gw.url + "/hf" in line for line in lines)
    pip_line = next(line for line in lines if "PIP_INDEX_URL" in line)
    assert "${D153_GATEWAY_TOKEN}@127.0.0.1" in pip_line and WORK_TOKEN not in "\n".join(lines)
    found = [json.loads(x)["id"] for x in run("search", "datasets", "s").splitlines()]
    assert "someone/open-sft" in found and not [x for x in found if x.startswith("princeton-nlp/")]
    info = json.loads(run("info", "someone/open-sft"))
    assert info["commit"] == REV and info["licenses"] == ["mit"] and "rows.jsonl" in info["files"]
    assert "license: mit" in run("card", "someone/open-sft")
    fetched = json.loads(run("fetch", "acme/embedder", "config.json", "--revision", REV, "--repo-type", "model"))
    assert fetched["rows"]["indexed"] is False
    papers = [json.loads(x) for x in run("arxiv", "search", "open rows").splitlines()]
    assert papers == [{"id": "2401.00001v1", "title": "A Dataset of Open Rows", "published": "2024-01-01T00:00:00Z",
                       "summary": "We release rows under an open license."}]
    assert json.loads(run("arxiv", "get", "2401.00001", "--format", "pdf", "--out", str(tmp_path / "p.pdf")))["bytes"] == len(PDF)


def test_work_client_search_options_reach_the_hub(gateway, fakes, tmp_path):
    """egress.py search passes --author, repeated --filter and --sort (highest first) to the Hub and explains them in --help."""
    gw = gateway()
    hub = fakes["hub"]
    env = dict(os.environ, D153_GATEWAY_URL=gw.url, D153_GATEWAY_TOKEN=WORK_TOKEN, D153_RESEARCH_DIR=str(tmp_path / "r"),
               PYTHONDONTWRITEBYTECODE="1")
    cli = [sys.executable, str(ROOT / "environment/tools/egress.py"), "search", "datasets"]
    before = len(hub.server.requests)
    out = subprocess.run(cli + ["open", "--author", "someone", "--filter", "license:mit", "--filter", "agents", "--sort", "downloads",
                                "--limit", "5000"], capture_output=True, text=True, env=env)
    assert out.returncode == 0, out.stderr
    found = [json.loads(x) for x in out.stdout.splitlines()]
    assert [x["id"] for x in found] == ["someone/open-sft"] and found[0]["licenses"] == ["mit"]
    query = parse_qs(urlsplit([r for r in hub.server.requests[before:] if r["path"].startswith("/api/datasets?")][0]["path"]).query)
    assert query == {"search": ["open"], "limit": ["1000"], "author": ["someone"], "filter": ["license:mit", "agents"],
                     "sort": ["downloads"], "direction": ["-1"]}
    out = subprocess.run(cli + ["--help"], capture_output=True, text=True, env=env)
    assert out.returncode == 0 and "--author" in out.stdout and "--filter" in out.stdout and "lastModified" in out.stdout
    assert "every word" in egress.search.__doc__ or "every word" in out.stdout or "must all occur" in out.stdout
    assert subprocess.run(cli + ["x", "--sort", "stars"], capture_output=True, text=True, env=env).returncode == 2


# PyPI and arXiv (decision 15 e and f) ----------------------------------------

def test_pypi_current_index_for_work_tooling(gateway, fakes, tmp_path):
    gw = gateway()
    base = gw.url + "/pypi/simple"
    basic = {"Authorization": "Basic " + base64.b64encode(f"d153:{WORK_TOKEN}".encode()).decode()}
    assert http(base + "/d153demo/")[0] == 401
    assert http(base + "/d153demo/", headers=auth(OP_TOKEN))[0] == 403  # an operator token is not a Work tool
    status, _, page = http(base + "/d153demo/", headers=basic)
    assert status == 200 and b"d153demo-1.0-py3-none-any.whl" in page and b"d153demo-2.0-py3-none-any.whl" in page  # no cutoff
    assert b'data-core-metadata="sha256=' in page
    status, headers, data = http(base + "/D153Demo/", headers=dict(basic, Accept="application/vnd.pypi.simple.v1+json"))
    page_json = json.loads(data)
    assert status == 200 and headers["content-type"].startswith("application/vnd.pypi.simple.v1+json")
    assert [f["url"] for f in page_json["files"]] == ["../../files/d153demo-1.0-py3-none-any.whl", "../../files/d153demo-2.0-py3-none-any.whl"]
    status, _, meta = http(gw.url + "/pypi/files/d153demo-2.0-py3-none-any.whl.metadata", headers=basic)
    assert status == 200 and meta == WHEEL_METADATA
    assert http(gw.url + "/pypi/files/d153demo-1.0-py3-none-any.whl.metadata", headers=basic)[0] == 404
    # benchmark packages are refused, pages and files
    status, _, body = http(base + "/swebench/", headers=basic)
    assert status == 403 and b"egress.pypi.deny" in body
    assert http(gw.url + "/pypi/files/swebench-4.0.3-py3-none-any.whl", headers=basic)[0] == 403
    assert http(base + "/nonexistent-project/", headers=basic)[0] == 404
    assert http(base + "/d153demo/", "POST", b"x", basic)[0] == 405
    if importlib.util.find_spec("pip") is not None:
        url = gw.url.replace("http://", f"http://d153:{WORK_TOKEN}@") + "/pypi/simple"
        out = subprocess.run([sys.executable, "-m", "pip", "download", "--no-deps", "--no-cache-dir", "--disable-pip-version-check",
                              "--index-url", url, "-d", str(tmp_path / "dl"), "d153demo"],
                             capture_output=True, text=True, env=dict(os.environ, PIP_CONFIG_FILE=os.devnull, PYTHONDONTWRITEBYTECODE="1"))
        assert out.returncode == 0, out.stderr
        assert [p.name for p in (tmp_path / "dl").iterdir()] == ["d153demo-2.0-py3-none-any.whl"]
    else:
        status, _, wheel = http(gw.url + "/pypi/files/d153demo-2.0-py3-none-any.whl", headers=basic)
        assert status == 200 and wheel == fakes["pypi"].files["d153demo-2.0-py3-none-any.whl"][0]
    files = [r for r in gw.log("pypi") if r.get("kind") == "file" and r.get("status") == 200]
    assert files and files[-1]["checked"] is True and files[-1]["token"] == "work"
    assert files[-1]["sha256"] == hashlib.sha256(fakes["pypi"].files["d153demo-2.0-py3-none-any.whl"][0]).hexdigest()
    assert [r["refused"] for r in gw.log("pypi") if r.get("refused")] == ["deny", "deny"]
    logs = "".join((Path(gw.config.state_dir) / "logs" / n).read_text() for n in ("pypi.jsonl", "access.jsonl"))
    assert WORK_TOKEN not in logs


def test_arxiv_is_read_only(gateway, fakes, tmp_path):
    gw = gateway()
    base = gw.url + "/arxiv"
    status, headers, body = http(base + "/api/query?search_query=all:open+rows&max_results=3", headers=auth())
    assert status == 200 and body == ATOM and headers["content-type"] == "application/atom+xml"
    assert http(base + "/abs/2401.00001", headers=auth())[2] == b"<html>A Dataset of Open Rows</html>"
    status, headers, body = http(base + "/pdf/2401.00001", headers=auth())  # a redirect inside arXiv is followed
    assert status == 200 and body == PDF and headers["content-type"] == "application/pdf"
    assert http(base + "/abs/2401.00002", headers=auth())[0] == 502  # never followed away from arXiv
    assert http(base + "/abs/2401.00001", "POST", b"x", auth())[0] == 405
    assert http(base + "/login", headers=auth())[0] == 404
    assert http(base + "/abs/2401.00001")[0] == 401
    rows = gw.log("arxiv")
    assert [r["status"] for r in rows] == [200, 200, 200] and all(r["token"] == "work" for r in rows)


def test_github_stays_blocked(gateway, fakes):
    gw = gateway()
    for path in ("/github/django/django", "/raw/django/django/main/setup.py", "/hf/../github.com"):
        assert http(gw.url + path, headers=auth())[0] in (400, 404)
    deny = json.loads(POLICY.read_text())
    assert "github.com" in deny["deny"]["hosts"] and "GitHub" in deny["egress"]["blocked"]


# Agent route with a Claude OAuth token (decision 10) ---------------------------

def test_agent_route_anthropic_oauth(gateway, fakes, tmp_path):
    gw = gateway(provider="anthropic-oauth")
    request = {"model": "claude-opus-5-5", "stream": True, "max_tokens": 64, "system": SYSTEM_TEXT,
               "messages": [{"role": "user", "content": "Write the file."}],
               "tools": [{"name": "Write", "input_schema": {"type": "object"}}, {"type": "web_fetch_20250910", "name": "web_fetch"}]}
    for presented in ({"x-api-key": WORK_TOKEN}, {"Authorization": "Bearer " + WORK_TOKEN}):  # API key mode and auth token mode
        before = len(fakes["provider"].server.requests)
        status, headers, body = http(gw.url + "/agent/v1/messages?beta=true", "POST", json.dumps(request).encode(),
                                     dict(presented, **{"anthropic-version": "2023-06-01", "Content-Type": "application/json",
                                                        "anthropic-beta": "claude-code-20250219,web-fetch-2025-09-10,"
                                                                          "fine-grained-tool-streaming-2025-05-14"}))
        assert status == 200 and headers["content-type"].startswith("text/event-stream") and body == fakes["provider"].sent[-1]
        up = fakes["provider"].server.requests[before]
        assert up["path"] == "/anthropic-oauth/v1/messages?beta=true"
        assert up["headers"]["authorization"] == "Bearer " + OAUTH_TOKEN and "x-api-key" not in up["headers"]
        assert up["headers"]["anthropic-beta"] == "claude-code-20250219,fine-grained-tool-streaming-2025-05-14,oauth-2025-04-20"
        assert [tool["name"] for tool in json.loads(up["body"])["tools"]] == ["Write"]
    # no client beta at all: the oauth value alone
    status, _, _ = http(gw.url + "/agent/v1/messages/count_tokens", "POST", json.dumps({"model": "claude-opus-5-5"}).encode(),
                        {"x-api-key": WORK_TOKEN, "anthropic-version": "2023-06-01"})
    assert status == 200 and fakes["provider"].server.requests[-1]["headers"]["anthropic-beta"] == "oauth-2025-04-20"
    assert http(gw.url + "/agent/v1/messages", "POST", b"{}", {"x-api-key": "not-a-token"})[0] == 401
    assert len(gw.wait_log("agent", count=2)) == 2  # recorded right after each response's last byte
    _, values = snapshot_values(gw, tmp_path)
    assert shingles.fingerprints(AGENT_TEXT) <= values and shingles.fingerprints(FILE_TEXT) <= values
    assert not shingles.fingerprints(SYSTEM_TEXT) & values
    records = state.read_jsonl(Path(gw.config.state_dir) / "logs" / "agent.jsonl")
    assert len(records) == 2 and all(r["count"] > 0 and r["stream"] is True for r in records)
    text = "".join((Path(gw.config.state_dir) / "logs" / n).read_text() for n in ("access.jsonl", "agent.jsonl", "events.jsonl"))
    assert OAUTH_TOKEN not in text and WORK_TOKEN not in text


def test_oauth_config_rules_and_secret_errors(tmp_path, fakes):
    path = make_config(tmp_path, fakes, provider="anthropic-oauth")
    cfg = config_mod.Config(path)
    assert cfg.agent_auth == "oauth" and cfg.agent_oauth_beta == "oauth-2025-04-20" and cfg.agent_key == OAUTH_TOKEN
    raw = json.loads(path.read_text())
    for change in ({"provider": "openai"}, {"oauth_beta": "two values"}):
        bad = dict(raw, agent=dict(raw["agent"], **change))
        p = tmp_path / "bad.json"
        p.write_text(json.dumps(bad))
        with pytest.raises(config_mod.ConfigError):
            config_mod.Config(p)
    secret_dir = tmp_path / "secret-dir-name"
    bad = dict(raw, agent=dict(raw["agent"], key_file=str(secret_dir / "missing")))
    p = tmp_path / "bad.json"
    p.write_text(json.dumps(bad))
    with pytest.raises(config_mod.ConfigError) as exc:
        config_mod.Config(p)
    assert "secret-dir-name" not in str(exc.value)  # an error never names the secret file


# ChatGPT login of the agent route (agent.auth chatgpt) ---------------------

CHAT_ACCOUNT = "acct-fake-0001"
CHAT_MODEL = "gpt-6.1-sol"
# What codex 0.162.1 in API key mode sends besides its key (captured on loopback with fake credentials).
CODEX_HEADERS = {"Content-Type": "application/json", "Accept": "text/event-stream", "version": "0.162.1",
                 "originator": "codex_exec", "x-openai-internal-codex-responses-lite": "true", "session-id": "s-1",
                 "thread-id": "t-1"}


def fake_jwt(claims):
    def enc(obj):
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()
    return enc({"alg": "none", "typ": "JWT"}) + "." + enc(claims) + ".c2lnbmF0dXJl"


class FakeChatGPT:
    """The ChatGPT Codex backend and its OAuth token endpoint: rotating refresh tokens, revocable access tokens."""

    def __init__(self, lifetime=10 * 86400):
        self.lock = threading.Lock()
        self.lifetime = lifetime
        self.valid = set()           # access tokens the backend accepts
        self.refresh_token = None    # the one refresh token the token endpoint accepts
        self.used = set()            # refresh tokens spent already (presented again: refresh_token_reused)
        self.minted = []             # every token value handed out, for the leak checks
        self.refresh_calls = []
        self.refresh_mode = "ok"     # ok, transient (500), challenge (403 page) or badchunk (a broken chunked answer)
        self.refuse_all = False      # the backend refuses every token (an outage or account flag a refresh cannot cure)
        self.sse_ctype = True        # False: event streams without a Content-Type (as the live backend sends them)
        self.refresh_delay = 0.0
        self.sent = []
        self.script = []             # answers of the next responses calls: fn(handler, extra headers), then the default
        self.server = FakeServer(self.handle)

    def mint(self, exp_in=None, age=0):
        """A login: id, access and refresh tokens; the access token is accepted and the refresh token current."""
        now = int(time.time())
        exp_in = self.lifetime if exp_in is None else exp_in
        claim = {chatgpt_mod.AUTH_CLAIM: {"chatgpt_account_id": CHAT_ACCOUNT, "chatgpt_plan_type": "pro"}}
        with self.lock:
            n = len(self.minted)
            tokens = {"id_token": fake_jwt({"iat": now - age, "exp": now + exp_in, "email": "probe@example.invalid", **claim}),
                      "access_token": fake_jwt({"iat": now - age, "exp": now + exp_in, "n": n, **claim}),
                      "refresh_token": f"fake-refresh-{n}-{secrets.token_hex(8)}", "account_id": CHAT_ACCOUNT}
            self.valid.add(tokens["access_token"])
            self.refresh_token = tokens["refresh_token"]
            self.minted += [tokens["id_token"], tokens["access_token"], tokens["refresh_token"]]
        return tokens

    def revoke(self):
        with self.lock:
            self.valid.clear()

    def handle(self, h, method, path, headers, body):
        if path == "/oauth/token":
            obj = json.loads(body or b"{}")
            with self.lock:
                self.refresh_calls.append({"body": obj, "headers": {k.lower(): v for k, v in headers.items()}})
                mode, presented = self.refresh_mode, obj.get("refresh_token")
                reused = presented in self.used
                good = (presented == self.refresh_token and obj.get("client_id") == chatgpt_mod.DEFAULT_CLIENT_ID
                        and obj.get("grant_type") == "refresh_token" and set(obj) == {"client_id", "grant_type", "refresh_token"})
                if good and not reused and mode == "ok":
                    self.used.add(presented)
            if self.refresh_delay:
                time.sleep(self.refresh_delay)
            if mode == "transient":
                return reply(h, 500, b'{"error":"server_error"}')
            if mode == "challenge":
                return reply(h, 403, b"<html>checking your browser</html>", "text/html")
            if mode == "badchunk":
                h.send_response(200)
                h.send_header("Content-Type", "application/json")
                h.send_header("Transfer-Encoding", "chunked")
                h.end_headers()
                h.wfile.write(b"zz\r\n{")
                h.close_connection = True
                return None
            if reused:
                return reply(h, 401, json.dumps({"error": {"message": "already used", "type": "invalid_request_error",
                                                           "code": "refresh_token_reused"}}).encode())
            if not good:
                return reply(h, 400, b'{"error":"invalid_request"}')
            tokens = self.mint()
            return reply(h, 200, json.dumps({"id_token": tokens["id_token"], "access_token": tokens["access_token"],
                                             "refresh_token": tokens["refresh_token"], "token_type": "Bearer",
                                             "expires_in": self.lifetime}).encode())
        if path.startswith("/backend-api/codex/"):
            token = (headers.get("Authorization") or "")[len("Bearer "):]
            with self.lock:
                ok = token in self.valid and headers.get("chatgpt-account-id") == CHAT_ACCOUNT and not self.refuse_all
            if not ok:
                return reply(h, 401, b'{"detail":"Unauthorized"}', headers=[("x-openai-authorization-error", "token_expired")])
            extra = [("Set-Cookie", "__cf_bm=fake-cookie; path=/"), ("x-codex-primary-used-percent", "12"),
                     ("x-codex-primary-window-minutes", "300")]
            sub = path[len("/backend-api/codex/"):]
            if sub.split("?", 1)[0] == "models":
                return reply(h, 200, b'{"models":[]}', headers=extra)
            if sub == "responses":
                with self.lock:
                    step = self.script.pop(0) if self.script else None
                if step is not None:
                    self.sent.append(step(h, extra))
                    return None
                self.sent.append(sse(h, responses_events(), headers=extra, ctype=self.sse_ctype))
                return None
        return reply(h, 404, b"{}")


def chatgpt_config(tmp, fakes, chat, *, exp_in=None, age=0, margin=3600, models=(CHAT_MODEL,), transcript=None,
                   agent_extra=None):
    """A gateway configuration with agent.auth chatgpt and its login file (state/auth/, mode 600 in a mode 700 dir)."""
    path = make_config(tmp, fakes)
    raw = json.loads(path.read_text())
    auth_dir = tmp / "state" / "auth"
    auth_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(auth_dir, 0o700)
    auth_file = auth_dir / "chatgpt-auth.json"
    login = {"auth_mode": "chatgpt", "OPENAI_API_KEY": None, "tokens": chat.mint(exp_in, age),
             "last_refresh": "2026-10-13T09:40:00.000000Z", "kept_field": {"x": 1}}
    auth_file.write_text(json.dumps(login, indent=2))
    os.chmod(auth_file, 0o600)
    raw["agent"] = {"enabled": True, "provider": "openai", "auth": "chatgpt", "auth_file": str(auth_file),
                    "upstream_base_url": chat.server.url + "/backend-api/codex", "allowed_models": list(models),
                    "chatgpt": {"refresh_url": chat.server.url + "/oauth/token", "refresh_margin_sec": margin}}
    if transcript is not None:
        raw["agent"]["transcript"] = transcript
    raw["agent"].update(agent_extra or {})
    path.write_text(json.dumps(raw, indent=1))
    return path, auth_file


@pytest.fixture
def chat():
    fake = FakeChatGPT()
    yield fake
    fake.server.close()


@pytest.fixture
def chat_gateway(tmp_path, fakes, chat):
    started = []

    def start(**kwargs):
        path, auth_file = chatgpt_config(tmp_path / f"cg{len(started)}", fakes, chat, **kwargs)
        gw = GatewayThread(path)
        started.append(gw)
        return gw, auth_file

    yield start
    for gw in started:
        if gw.thread.is_alive():
            gw.stop()


def codex_request(model=CHAT_MODEL, extra_tools=()):
    """A Responses body shaped like codex's: no top level tools, its tools in an additional_tools input item."""
    return {"model": model, "stream": True, "store": False, "tool_choice": "auto", "parallel_tool_calls": False,
            "reasoning": {"effort": "xhigh", "context": "all_turns"}, "include": ["reasoning.encrypted_content"],
            "input": [{"type": "additional_tools", "id": "at_1", "role": "developer",
                       "tools": [{"type": "namespace", "name": "functions", "description": "d",
                                  "tools": [{"type": "custom", "name": "exec", "description": "run"},
                                            {"type": "function", "name": "wait", "parameters": {"type": "object"}},
                                            *extra_tools]}]},
                      {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Fix it"}]}]}


def post_codex(gw, request=None, headers=None):
    return http(gw.url + "/agent/responses", "POST", json.dumps(request or codex_request()).encode(),
                dict(CODEX_HEADERS, **auth(), **(headers or {})))


def files_holding(root, needles, skip=()):
    """(file, needle) for every needle found in a file under root (gzip segments decompressed)."""
    found = []
    for path in sorted(Path(root).rglob("*")):
        if not path.is_file() or any(s == path or s in path.parents for s in skip):
            continue
        data = path.read_bytes()
        if path.suffix == ".gz":
            data = gzip.decompress(data)
        found += [(str(path), n[:12]) for n in needles if n.encode() in data]
    return found


def test_chatgpt_strip_tools_inside_additional_tools_and_namespaces():
    deny = json.loads(POLICY.read_text())["agent_tools"]["deny"]
    obj = codex_request(extra_tools=[{"type": "web_search"}, {"type": "image_generation", "name": "img"}])
    obj["input"][0]["tools"].append({"type": "namespace", "name": "outer", "tools": [
        {"type": "web_search_preview"}, {"type": "namespace", "name": "deep", "tools": [{"type": "mcp", "server_label": "x"}]}]})
    obj["input"].append({"type": "additional_tools", "role": "developer", "tools": [{"type": "file_search"}]})
    events = agent_mod.strip_tools(obj, deny)
    assert [t["name"] for t in obj["input"][0]["tools"]] == ["functions"]  # an emptied namespace goes
    assert [t["name"] for t in obj["input"][0]["tools"][0]["tools"]] == ["exec", "wait"]
    assert [i["type"] for i in obj["input"]] == ["additional_tools", "message"]  # an emptied additional_tools item goes
    assert obj["tool_choice"] == "auto" and obj["parallel_tool_calls"] is False  # no top level tool was removed
    assert {e.get("tool") for e in events} >= {"web_search", "image_generation", "web_search_preview", "mcp", "file_search"}
    assert {"tool": "web_search", "name": None, "in": "input/0/functions"} in events
    top = {"tools": [{"type": "namespace", "name": "ns", "tools": [{"type": "function", "name": "f"}, {"type": "code_interpreter"}]}],
           "tool_choice": "auto"}
    agent_mod.strip_tools(top, deny)
    assert top == {"tools": [{"type": "namespace", "name": "ns", "tools": [{"type": "function", "name": "f"}]}],
                   "tool_choice": "auto"}
    clean = codex_request()
    assert agent_mod.strip_tools(clean, deny) == [] and clean == codex_request()


def test_chatgpt_config_rules(tmp_path, fakes, chat):
    path, auth_file = chatgpt_config(tmp_path, fakes, chat)
    cfg = config_mod.Config(path)
    assert (cfg.agent_provider, cfg.agent_auth, cfg.agent_key, cfg.agent_allowed_models) == ("openai", "chatgpt", "", [CHAT_MODEL])
    assert [p.pattern for p in cfg.agent_paths] == chatgpt_mod.CHATGPT_PATHS
    assert cfg.agent_auth_file == auth_file and cfg.agent_chatgpt.client_id == chatgpt_mod.DEFAULT_CLIENT_ID
    assert cfg.agent_chatgpt.margin == 3600 and cfg.agent_chatgpt.routing_hint is True
    raw = json.loads(path.read_text())
    tokens = json.loads(auth_file.read_text())["tokens"]

    def refused(change=None, contains=""):
        data = dict(raw)
        if change is not None:
            data["agent"] = {k: v for k, v in dict(raw["agent"], **change).items() if v is not None}
        p = tmp_path / "bad.json"
        p.write_text(json.dumps(data))
        with pytest.raises(config_mod.ConfigError) as exc:
            config_mod.Config(p)
        message = str(exc.value)
        assert contains in message and str(auth_file) not in message, message  # never the file's path
        assert not any(v in message for v in tokens.values()), message  # never a value
        return message

    refused({"provider": "anthropic"}, "needs agent.provider openai")
    refused({"allowed_models": None}, "allowed_models is required")
    refused({"allowed_models": ["two words"]}, "allowed_models")
    refused({"auth_file": None}, "auth_file is required")
    refused({"auth_file": "/dev/fd/3"}, "file descriptor")
    outside = tmp_path / "outside.json"
    outside.write_text(auth_file.read_text())
    os.chmod(outside, 0o600)
    refused({"auth_file": str(outside)}, "inside state_dir")
    for sub in ("receipts", "teacher", "cache", "logs"):
        refused({"auth_file": str(tmp_path / "state" / sub / "auth.json")}, sub + "/")
    refused({"auth_file": str(tmp_path / "state" / "tx" / "auth.json"),
             "transcript": {"enabled": True, "dir": str(tmp_path / "state" / "tx")}}, "transcript")
    refused({"chatgpt": {"refresh_url": "ftp://x/"}}, "refresh_url")
    refused({"chatgpt": {"refresh_margin_sec": -1}}, "positive")
    refused({"chatgpt": {"refresh_headers": {"Authorization": "x"}}}, "refresh_headers")
    # the file: mode, its directory, a link, the content
    os.chmod(auth_file, 0o644)
    refused(contains="mode 600")
    assert config_mod.Config(path, read_secrets=False).agent_auth_file == auth_file  # a reload (SIGHUP) does not read it
    os.chmod(auth_file, 0o600)
    os.chmod(auth_file.parent, 0o770)
    refused(contains="directory")
    os.chmod(auth_file.parent, 0o700)
    link = auth_file.parent / "link.json"
    link.symlink_to(auth_file)
    refused({"auth_file": str(link)}, "regular file")
    original = auth_file.read_text()
    for content, contains in (("not json", "not JSON"), (json.dumps({"tokens": {"access_token": "a"}}), "refresh_token"),
                              (json.dumps({"auth_mode": "apikey", "tokens": tokens}), "auth_mode"),
                              (json.dumps({"tokens": dict(tokens, account_id=None, id_token="x", access_token="y")}),
                               "account id")):
        auth_file.write_text(content)
        refused(contains=contains)
    auth_file.write_text(original)
    assert config_mod.Config(path).agent_auth == "chatgpt"


def test_chatgpt_agent_route_credential_paths_models_and_no_leaks(chat_gateway, chat, tmp_path):
    gw, auth_file = chat_gateway(transcript={"enabled": True, "dir": str(tmp_path / "transcript")})
    login = json.loads(auth_file.read_text())["tokens"]
    before = len(chat.server.requests)
    sneaky = {"chatgpt-account-id": "acct-of-the-client", "x-openai-account-routing-override": "other",
              "x-codex-routing-hint": "model=gpt-other", "Cookie": "a=b"}
    status, headers, body = post_codex(gw, codex_request(extra_tools=[{"type": "web_search"}, {"type": "image_generation"}]),
                                       sneaky)
    assert status == 200 and body == chat.sent[-1]  # the event stream byte for byte
    assert "set-cookie" not in headers and headers["x-codex-primary-used-percent"] == "12"
    up = chat.server.requests[before]
    assert up["path"] == "/backend-api/codex/responses"  # <gateway>/agent maps onto the backend base, no /v1
    assert up["headers"]["authorization"] == "Bearer " + login["access_token"]
    assert up["headers"]["chatgpt-account-id"] == CHAT_ACCOUNT
    assert up["headers"]["x-codex-routing-hint"] == "model=" + CHAT_MODEL
    assert not {"x-openai-account-routing-override", "cookie"} & set(up["headers"])
    assert up["headers"]["originator"] == "codex_exec" and up["headers"]["x-openai-internal-codex-responses-lite"] == "true"
    assert WORK_TOKEN not in json.dumps(up["headers"])
    sent = json.loads(up["body"])
    assert [t["name"] for t in sent["input"][0]["tools"][0]["tools"]] == ["exec", "wait"]
    assert sent["tool_choice"] == "auto" and sent["parallel_tool_calls"] is False
    assert gw.log("agent-tools")[-1]["action"] == "stripped"
    status, _, _ = http(gw.url + "/agent/models?client_version=0.162.1", headers=auth())
    assert status == 200 and chat.server.requests[-1]["path"] == "/backend-api/codex/models?client_version=0.162.1"
    count = len(chat.server.requests)
    for path in ("/agent/v1/responses", "/agent/chat/completions", "/agent/responses/resp_1", "/agent/responses/input_tokens"):
        status, _, body = http(gw.url + path, "POST", json.dumps(codex_request()).encode(), auth())
        assert status == 404 and json.loads(body)["error"]["code"] == "d153_path_not_allowed", path
    for request in (codex_request(model="gpt-other"), {k: v for k, v in codex_request().items() if k != "model"}):
        status, _, body = post_codex(gw, request)
        assert status == 400 and json.loads(body)["error"]["code"] == "d153_model_not_allowed"
    assert http(gw.url + "/agent/responses", "POST", b"not json", auth())[0] == 400
    assert len(chat.server.requests) == count  # nothing refused reached the provider
    assert [r["model"] for r in gw.log("agent-tools") if r["action"] == "model_refused"] == ["gpt-other", None, None]
    # the provider refuses the token: one refresh, the request again, the new token written back
    chat.revoke()
    status, _, _ = post_codex(gw)
    new = json.loads(auth_file.read_text())["tokens"]
    assert status == 200 and new["refresh_token"] != login["refresh_token"] and len(chat.refresh_calls) == 1
    assert chat.server.requests[-1]["headers"]["authorization"] == "Bearer " + new["access_token"]
    assert len(gw.wait_log("agent", count=2)) == 2  # both generations shingled (the 401 carried none)
    gw.stop()
    exchanges = list(transcript_mod().assemble(transcript_mod().iter_records(tmp_path / "transcript")))
    assert [e["status"] for e in exchanges if e["path"] == "responses"][-1] == 200
    retries = [r for r in transcript_mod().iter_records(tmp_path / "transcript") if r["type"] == "upstream_retry"]
    assert len(retries) == 1 and retries[0]["retried"] is True and retries[0]["status"] == 401
    # no credential in the state directory (but the login file), the transcript or the logs
    needles = chat.minted + [CHAT_ACCOUNT, "acct-of-the-client", WORK_TOKEN, "fake-cookie"]
    assert files_holding(Path(gw.config.state_dir), needles, skip=[auth_file.parent]) == []
    assert files_holding(tmp_path / "transcript", needles) == []
    assert report_of(gw)["provider_tools"]["model_refused"] == 3


def report_of(gw):
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    out = subprocess.run([sys.executable, str(ROOT / "setup" / "egress_gateway"), "report", "--config", str(gw.config.path)],
                         capture_output=True, text=True, check=True, env=env)
    return json.loads(out.stdout)


def test_chatgpt_event_stream_without_content_type_is_shingled(chat_gateway, chat):
    gw, _ = chat_gateway()
    chat.sse_ctype = False  # the live Codex backend streams its events with no Content-Type
    status, headers, body = post_codex(gw)
    assert status == 200 and body == chat.sent[-1] and "content-type" not in headers
    row = gw.wait_log("agent", count=1)[-1]
    assert row["stream"] is True and row["texts"] > 0 and row["chars"] > 0 and row.get("shape") != "not_json"


def test_chatgpt_proactive_refresh_rotates_and_persists(chat_gateway, chat):
    gw, auth_file = chat_gateway(exp_in=3600, age=10 * 86400, margin=86400)  # inside the margin at start
    old = json.loads(auth_file.read_text())
    rows = gw.wait_log("events", lambda r: r.get("event") == "chatgpt_refresh")
    assert rows and rows[0]["ok"] is True and rows[0]["reason"] == "proactive" and rows[0]["rotated"] and rows[0]["persisted"]
    assert rows[0]["access_expires_utc"].endswith("Z") and rows[0]["access_expires_kst"].endswith("KST")
    assert len(chat.refresh_calls) == 1
    call = chat.refresh_calls[0]
    assert call["body"] == {"client_id": chatgpt_mod.DEFAULT_CLIENT_ID, "grant_type": "refresh_token",
                            "refresh_token": old["tokens"]["refresh_token"]}  # codex's own request: JSON, no scope
    assert call["headers"]["content-type"] == "application/json" and call["headers"]["originator"] == "codex_exec"
    new = json.loads(auth_file.read_text())
    assert oct(auth_file.stat().st_mode & 0o777) == "0o600"
    assert new["tokens"]["refresh_token"] == chat.refresh_token != old["tokens"]["refresh_token"]
    assert new["tokens"]["access_token"] != old["tokens"]["access_token"] and new["tokens"]["id_token"] != old["tokens"]["id_token"]
    assert new["tokens"]["account_id"] == CHAT_ACCOUNT and new["kept_field"] == {"x": 1}  # every other field kept
    assert new["OPENAI_API_KEY"] is None and new["auth_mode"] == "chatgpt"
    assert new["last_refresh"].endswith("Z") and new["last_refresh"] > old["last_refresh"]
    assert not [p for p in auth_file.parent.iterdir() if p.name.endswith(".tmp")]
    status, _, _ = post_codex(gw)
    assert status == 200 and chat.server.requests[-1]["headers"]["authorization"] == "Bearer " + new["tokens"]["access_token"]
    assert gw.gw.chatgpt.due_at() > time.time() + 5 * 86400  # the next timer refresh is days away
    assert gw.gw.reload() and gw.gw.chatgpt.access_token == new["tokens"]["access_token"]  # SIGHUP leaves the login alone
    assert len(chat.refresh_calls) == 1
    start = [r for r in gw.log("events") if r.get("event") == "start"][-1]
    assert start["chatgpt"]["refresh_token_present"] and start["allowed_models"] == [CHAT_MODEL]
    assert not any(v in json.dumps(start) for v in old["tokens"].values())


def test_chatgpt_expired_token_is_refreshed_before_use(chat_gateway, chat):
    gw, auth_file = chat_gateway(exp_in=30)  # within a minute of its expiry: renewed before the request goes out
    status, _, _ = post_codex(gw)
    new = json.loads(auth_file.read_text())["tokens"]
    assert status == 200 and len(chat.refresh_calls) == 1
    assert chat.server.requests[-1]["headers"]["authorization"] == "Bearer " + new["access_token"]
    assert [r["reason"] for r in gw.log("events") if r.get("event") == "chatgpt_refresh"] == ["expired"]
    assert not [r for r in gw.log("events") if r.get("event") == "chatgpt_upstream_401"]


def test_chatgpt_failed_write_back_keeps_the_new_tokens_and_says_so(chat_gateway, chat):
    gw, auth_file = chat_gateway()
    old = auth_file.read_bytes()
    os.chmod(auth_file.parent, 0o500)  # the rename into the directory fails
    try:
        chat.revoke()
        status, _, _ = post_codex(gw)
        assert status == 200 and len(chat.refresh_calls) == 1 and auth_file.read_bytes() == old
        assert gw.gw.chatgpt.persist_pending and gw.gw.chatgpt.access_token != json.loads(old)["tokens"]["access_token"]
        assert [r for r in gw.log("events") if r.get("event") == "chatgpt_persist_failed"]
        env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
        out = subprocess.run([sys.executable, str(ROOT / "setup" / "egress_gateway"), "chatgpt-status", "--config",
                              str(gw.config.path)], capture_output=True, text=True, env=env)
        assert json.loads(out.stdout)["gateway"]["persist_failed"] is True
    finally:
        os.chmod(auth_file.parent, 0o700)
    assert gw.run(gw.gw.chatgpt._persist()) is True  # the timer retries the write the same way
    assert json.loads(auth_file.read_text())["tokens"]["refresh_token"] == chat.refresh_token
    assert [r for r in gw.log("events") if r.get("event") == "chatgpt_persisted"]


def test_chatgpt_concurrent_401s_share_one_refresh(chat_gateway, chat):
    gw, auth_file = chat_gateway()
    chat.refresh_delay = 0.5
    chat.revoke()  # the provider refuses the access token before its expiry
    results = []

    def call():
        results.append(post_codex(gw)[0])

    threads = [threading.Thread(target=call) for _ in range(5)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert results == [200] * 5 and len(chat.refresh_calls) == 1
    events = gw.log("events")
    assert sum(1 for r in events if r.get("event") == "chatgpt_refresh") == 1
    assert sum(1 for r in events if r.get("event") == "chatgpt_upstream_401") >= 2  # they did race
    new = json.loads(auth_file.read_text())["tokens"]
    assert gw.gw.chatgpt.access_token == new["access_token"]
    # a token refreshed moments ago that is refused again: the 401 goes to the client, no second refresh
    chat.refresh_delay = 0.0
    chat.revoke()
    status, _, body = post_codex(gw)
    assert status == 401 and json.loads(body) == {"detail": "Unauthorized"} and len(chat.refresh_calls) == 1


def test_chatgpt_refresh_failures_back_off_or_stop(chat_gateway, chat, tmp_path):
    gw, auth_file = chat_gateway()
    before = auth_file.read_bytes()
    chat.refresh_mode = "transient"
    chat.revoke()
    status, _, body = post_codex(gw)
    assert status == 503 and json.loads(body)["error"]["code"] == "d153_upstream_auth_unavailable"
    status, _, body = post_codex(gw)  # backing off: no second refresh
    assert status == 503 and len(chat.refresh_calls) == 1 and auth_file.read_bytes() == before
    row = [r for r in gw.log("events") if r.get("event") == "chatgpt_refresh"][-1]
    assert (row["ok"], row["permanent"], row["status"], row["retry_in"]) == (False, False, 500, 30)
    # the refresh token was spent elsewhere: refused for good, never tried again
    gw2, auth2 = chat_gateway()
    chat.refresh_mode = "ok"
    login = json.loads(auth2.read_text())
    chat.used.add(login["tokens"]["refresh_token"])
    chat.revoke()
    calls = len(chat.refresh_calls)
    for _ in range(2):
        status, _, body = post_codex(gw2)
        assert status == 401 and json.loads(body)["error"]["code"] == "d153_upstream_auth"
    assert len(chat.refresh_calls) == calls + 1 and json.loads(auth2.read_text()) == login
    row = [r for r in gw2.log("events") if r.get("event") == "chatgpt_refresh"][-1]
    assert (row["ok"], row["permanent"], row["status"], row["code"]) == (False, True, 401, "refresh_token_reused")
    assert gw2.gw.chatgpt.status()["dead"] == "refresh_token_reused"
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    out = subprocess.run([sys.executable, str(ROOT / "setup" / "egress_gateway"), "chatgpt-status", "--config",
                          str(gw2.config.path)], capture_output=True, text=True, env=env)
    status_out = json.loads(out.stdout)
    assert out.returncode == 1 and status_out["dead"] is True and status_out["ok"] is False
    assert status_out["access_seconds_left"] > 0  # the access token itself has not expired
    assert not any(v in out.stdout for v in login["tokens"].values())


def test_chatgpt_websocket_refresh_models_and_tools(chat_gateway, chat):
    ws_server = pytest.importorskip("websockets.sync.server")
    ws_client = pytest.importorskip("websockets.sync.client")
    from websockets.exceptions import ConnectionClosed
    heads, received = [], []

    def process_request(conn, request):
        heads.append({k.lower(): v for k, v in request.headers.raw_items()})
        token = (request.headers.get("Authorization") or "")[len("Bearer "):]
        if token not in chat.valid or request.headers.get("chatgpt-account-id") != CHAT_ACCOUNT:
            return conn.respond(401, "Unauthorized\n")
        return None

    def handler(conn):
        for message in conn:
            received.append(json.loads(message))
            for event in responses_events():
                conn.send(json.dumps(event))

    server = ws_server.serve(handler, "127.0.0.1", 0, process_request=process_request)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.socket.getsockname()[1]
        gw, auth_file = chat_gateway()
        gw.config.agent_upstream = f"http://127.0.0.1:{port}/backend-api/codex"
        chat.revoke()  # the handshake is refused once: refresh, then the handshake again
        client_headers = dict(auth(), **{"openai-beta": "responses_websockets=2026-02-06", "version": "0.162.1"})
        events = []
        with ws_client.connect(f"ws://127.0.0.1:{gw.port}/agent/responses", additional_headers=client_headers,
                               open_timeout=15) as conn:
            conn.send(json.dumps(dict(codex_request(extra_tools=[{"type": "web_search"}]), type="response.create")))
            while True:
                event = json.loads(conn.recv(timeout=10))
                events.append(event)
                if event["type"] == "response.completed":
                    break
        new = json.loads(auth_file.read_text())["tokens"]
        assert len(heads) == 2 and len(chat.refresh_calls) == 1
        assert heads[1]["authorization"] == "Bearer " + new["access_token"] and heads[1]["chatgpt-account-id"] == CHAT_ACCOUNT
        assert heads[1]["x-codex-routing-hint"] == "model=" + CHAT_MODEL and "sec-websocket-extensions" not in heads[1]
        assert heads[1]["openai-beta"] == "responses_websockets=2026-02-06" and WORK_TOKEN not in json.dumps(heads)
        assert [t["name"] for t in received[0]["input"][0]["tools"][0]["tools"]] == ["exec", "wait"]
        assert events == responses_events()
        for message in (dict(codex_request(model="gpt-other"), type="response.create"), {"type": "response.create"}):
            with ws_client.connect(f"ws://127.0.0.1:{gw.port}/agent/responses", additional_headers=client_headers,
                                   open_timeout=15) as conn:
                conn.send(json.dumps(message))
                with pytest.raises(ConnectionClosed) as exc:
                    conn.recv(timeout=10)
                assert exc.value.rcvd is not None and exc.value.rcvd.code == 1008
        assert len(received) == 1  # neither reached the provider
        refused = [r for r in gw.log("agent-tools") if r["action"] == "model_refused"]
        assert [(r["model"], r["transport"]) for r in refused] == [("gpt-other", "websocket"), (None, "websocket")]
    finally:
        server.shutdown()


def test_chatgpt_check_and_status_never_refresh(tmp_path, fakes, chat):
    path, auth_file = chatgpt_config(tmp_path, fakes, chat, exp_in=-60, age=86400)  # expired: a gateway would refresh it
    before = auth_file.read_bytes()
    tokens = json.loads(before)["tokens"]
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    cli = [sys.executable, str(ROOT / "setup" / "egress_gateway")]
    check = subprocess.run(cli + ["check", "--config", str(path)], capture_output=True, text=True, check=True, env=env)
    info = json.loads(check.stdout)
    assert info["agent_auth"] == "chatgpt" and info["allowed_models"] == [CHAT_MODEL]
    login = info["chatgpt"]
    assert login["access_seconds_left"] < 0 and login["plan_type"] == "pro"
    assert login["account_id_present"] is True and login["refresh_token_present"] is True
    utc = datetime.datetime.strptime(login["access_expires_utc"], "%Y-%m-%dT%H:%M:%SZ")
    kst = datetime.datetime.strptime(login["access_expires_kst"], "%Y-%m-%d %H:%M KST")
    assert kst - utc.replace(second=0) == datetime.timedelta(hours=9)
    status = subprocess.run(cli + ["chatgpt-status", "--config", str(path)], capture_output=True, text=True, env=env)
    assert status.returncode == 1 and json.loads(status.stdout)["ok"] is False
    assert chat.refresh_calls == [] and auth_file.read_bytes() == before
    for text in (check.stdout, check.stderr, status.stdout, status.stderr):
        assert not any(v in text for v in tokens.values())
    # a valid login: exit 0
    path2, _ = chatgpt_config(tmp_path / "valid", fakes, chat)
    status = subprocess.run(cli + ["chatgpt-status", "--config", str(path2)], capture_output=True, text=True, env=env)
    assert status.returncode == 0 and json.loads(status.stdout)["ok"] is True and chat.refresh_calls == []


def test_chatgpt_login_is_locked_by_one_process(tmp_path, fakes, chat):
    path, auth_file = chatgpt_config(tmp_path, fakes, chat)
    holder = subprocess.Popen([sys.executable, "-c", (
        "import sys, time; sys.path.insert(0, sys.argv[1]); from egress_gateway import chatgpt; "
        "chatgpt.acquire_lock(sys.argv[2]); print('held', flush=True); time.sleep(60)"),
        str(ROOT / "setup"), str(auth_file)], stdout=subprocess.PIPE, text=True,
        env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1"))
    try:
        assert holder.stdout.readline().strip() == "held"
        with pytest.raises(chatgpt_mod.AuthFileError) as exc:  # a second gateway refuses to start
            chatgpt_mod.TokenStore(auth_file, chatgpt_mod.Settings(), None, lambda *a, **k: None)
        assert "another gateway process" in str(exc.value) and str(auth_file) not in str(exc.value)
        cli = [sys.executable, str(ROOT / "setup" / "egress_gateway")]
        env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
        assert subprocess.run(cli + ["check", "--config", str(path)], capture_output=True, env=env).returncode == 0
        status = subprocess.run(cli + ["chatgpt-status", "--config", str(path)], capture_output=True, text=True, env=env)
        assert status.returncode == 0  # read only tools take no lock
        assert json.loads(status.stdout)["gateway"]["lock_holder"].endswith(str(holder.pid))
    finally:
        holder.kill()
        holder.wait()
    store = chatgpt_mod.TokenStore(auth_file, chatgpt_mod.Settings(), None, lambda *a, **k: None)
    lock = Path(str(auth_file) + chatgpt_mod.LOCK_SUFFIX)
    assert oct(lock.stat().st_mode & 0o777) == "0o600" and lock.read_text().split()[-1] == str(os.getpid())
    asyncio.run(store.close())
    assert store.lock_fd is None


def test_chatgpt_write_back_is_serialized_and_keeps_the_newest(tmp_path, fakes, chat, monkeypatch):
    _, auth_file = chatgpt_config(tmp_path, fakes, chat)
    store = chatgpt_mod.TokenStore(auth_file, chatgpt_mod.Settings(), None, lambda *a, **k: None)
    written = []
    real_write = chatgpt_mod.write_auth_file

    def rotate(name):
        store.data = dict(store.data, tokens=dict(store.data["tokens"], refresh_token=name))
        store.generation += 1

    def slow_write(path, data):
        written.append(data["tokens"]["refresh_token"])
        if len(written) == 1:
            rotate("newer")  # a rotation lands while the first write runs
        real_write(path, data)

    monkeypatch.setattr(chatgpt_mod, "write_auth_file", slow_write)
    rotate("first")

    async def both():
        return await asyncio.gather(store._persist(), store._persist())

    assert asyncio.run(both()) == [True, True]
    assert written == ["first", "newer"]  # one write at a time, the newer generation written last
    assert json.loads(auth_file.read_text())["tokens"]["refresh_token"] == "newer"
    assert store.written == store.generation and not store.persist_pending
    asyncio.run(store.close())


def test_chatgpt_refresh_cooldown_and_forced_refresh(chat_gateway, chat):
    gw, auth_file = chat_gateway()
    chat.refuse_all = True  # a refresh does not cure it
    status, _, _ = post_codex(gw)
    assert status == 401 and len(chat.refresh_calls) == 1
    store = gw.gw.chatgpt
    assert 290 <= store.status()["reactive_cooldown_sec"] <= 300 and store.cooldown_sec == 300
    store.refreshed_at -= 120  # past the one minute guard: only the cooldown holds refreshes now
    status, _, _ = post_codex(gw)
    assert status == 401 and len(chat.refresh_calls) == 1  # suppressed
    rows = [r for r in gw.log("events") if r.get("event") == "chatgpt_refresh_suppressed"]
    assert [r["reason"] for r in rows] == ["refused_after_refresh", "upstream_401"]
    store.refused_after_refresh()
    assert store.cooldown_sec == 600  # doubles, up to an hour
    chat.refuse_all = False
    status, _, _ = post_codex(gw)  # 2xx again: the cooldown ends
    assert status == 200 and store.status()["reactive_cooldown_sec"] is None and store.cooldown_sec == 0
    old = json.loads(auth_file.read_text())["tokens"]["refresh_token"]
    gw.run(store.force_refresh())  # SIGUSR1: one refresh now, whatever the expiry
    assert len(chat.refresh_calls) == 2 and json.loads(auth_file.read_text())["tokens"]["refresh_token"] != old
    assert [r["reason"] for r in gw.log("events") if r.get("event") == "chatgpt_refresh"][-1] == "operator"
    # a broken (truncated chunked) refresh answer is transient: back off, 503, nothing marked dead
    chat.refresh_mode = "badchunk"
    store.refreshed_at -= 120
    chat.revoke()
    status, _, body = post_codex(gw)
    assert status == 503 and json.loads(body)["error"]["code"] == "d153_upstream_auth_unavailable"
    row = [r for r in gw.log("events") if r.get("event") == "chatgpt_refresh"][-1]
    assert row["ok"] is False and row["permanent"] is False and row["retry_in"] == 30 and store.dead is None


def test_chatgpt_request_screens_methods_duplicates_efforts_tiers(chat_gateway, chat):
    gw, _ = chat_gateway(agent_extra={"allowed_reasoning_efforts": ["xhigh"]})
    count = len(chat.server.requests)
    for method, path in (("PUT", "/agent/responses"), ("GET", "/agent/responses"), ("POST", "/agent/models"),
                         ("PATCH", "/agent/responses/compact")):
        status, _, body = http(gw.url + path, method, json.dumps(codex_request()).encode(), auth())
        assert status == 405 and json.loads(body)["error"]["code"] == "d153_method_not_allowed", (method, path)
    duplicate = json.dumps(codex_request()).replace('"model": "gpt-6.1-sol"', '"model": "gpt-other", "model": "gpt-6.1-sol"')
    duplicate_tools = '{"tools": [{"type": "web_search"}], "tools": [], ' + json.dumps(codex_request())[1:]
    for body_text in (duplicate, duplicate_tools):
        status, _, body = http(gw.url + "/agent/responses", "POST", body_text.encode(), dict(CODEX_HEADERS, **auth()))
        assert status == 400 and json.loads(body)["error"]["code"] == "d153_duplicate_key"
    cases = ((dict(codex_request(), reasoning={"effort": "max"}), "d153_effort_not_allowed"),
             (dict(codex_request(), service_tier="priority"), "d153_service_tier_not_allowed"),
             (dict(codex_request(), session={"model": "gpt-other"}), "d153_model_not_allowed"))
    for request, code in cases:
        status, _, body = post_codex(gw, request)
        assert status == 400 and json.loads(body)["error"]["code"] == code
    assert len(chat.server.requests) == count  # nothing refused reached the provider
    actions = [r["action"] for r in gw.log("agent-tools")]
    assert actions.count("method_refused") == 4 and actions.count("duplicate_key_refused") == 2
    assert {"effort_refused", "service_tier_refused", "model_refused"} <= set(actions)
    assert post_codex(gw)[0] == 200  # xhigh, no service tier: passes
    assert post_codex(gw, {k: v for k, v in codex_request().items() if k != "reasoning"})[0] == 200  # none named: passes
    deny = json.loads(POLICY.read_text())["agent_tools"]["deny"]
    other = {"model": "x", "input": [{"type": "tool_search_output", "tools": [{"type": "web_search"}]},
                                     {"type": "tool_search_output", "tools": [{"type": "function", "name": "f"},
                                                                              {"type": "file_search"}]}]}
    events = agent_mod.strip_tools(other, deny)  # every input item with a tools list is screened
    assert other["input"] == [{"type": "tool_search_output", "tools": [{"type": "function", "name": "f"}]}]
    assert {e.get("tool") for e in events} >= {"web_search", "file_search"}


def test_chatgpt_websocket_refuses_other_messages_and_duplicates(chat_gateway, chat):
    ws_server = pytest.importorskip("websockets.sync.server")
    ws_client = pytest.importorskip("websockets.sync.client")
    from websockets.exceptions import ConnectionClosed
    received = []

    def handler(conn):
        for message in conn:
            received.append(message)
            for event in responses_events():
                conn.send(json.dumps(event))

    server = ws_server.serve(handler, "127.0.0.1", 0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.socket.getsockname()[1]
        gw, _ = chat_gateway()
        gw.config.agent_upstream = f"http://127.0.0.1:{port}/backend-api/codex"
        good = json.dumps(dict(codex_request(), type="response.create"))
        for message in (json.dumps({"type": "session.update", "session": {"model": CHAT_MODEL}}),
                        json.dumps({"type": "response.create", "response": {"model": CHAT_MODEL},
                                    "session": {"model": "gpt-other"}}),
                        good.replace('"model": "gpt-6.1-sol"', '"model": "gpt-other", "model": "gpt-6.1-sol"'),
                        json.dumps(dict(codex_request(), type="response.create", service_tier="flex"))):
            with ws_client.connect(f"ws://127.0.0.1:{gw.port}/agent/responses", additional_headers=auth(),
                                   open_timeout=15) as conn:
                conn.send(message)
                with pytest.raises(ConnectionClosed) as exc:
                    conn.recv(timeout=10)
                assert exc.value.rcvd is not None and exc.value.rcvd.code == 1008
        assert received == []
        refused = [r["action"] for r in gw.log("agent-tools") if r.get("transport") == "websocket"]
        assert refused == ["ws_message_refused", "model_refused", "duplicate_key_refused", "service_tier_refused"]
    finally:
        server.shutdown()


def test_chatgpt_urls_must_be_tls(tmp_path, fakes, chat):
    path, _ = chatgpt_config(tmp_path, fakes, chat)
    raw = json.loads(path.read_text())
    for change in ({"upstream_base_url": "http://backend.example.invalid/backend-api/codex"},
                   {"chatgpt": {"refresh_url": "http://auth.example.invalid/oauth/token"}}):
        bad = dict(raw, agent=dict(raw["agent"], **change))
        p = tmp_path / "bad.json"
        p.write_text(json.dumps(bad))
        with pytest.raises(config_mod.ConfigError) as exc:
            config_mod.Config(p)
        assert "https" in str(exc.value)
    assert config_mod.Config(path).agent_upstream.startswith("http://127.0.0.1")  # loopback stays allowed (tests)


# Capacity retries of the agent route (capacity.py) -------------------------------

def ev(obj):
    """One event as the Codex backend frames it."""
    return f"event: {obj['type']}\ndata: {json.dumps(obj)}\n\n".encode()


OVERLOADED = {"message": "Our servers are currently overloaded. Please try again later.",
              "type": "service_unavailable_error", "param": None, "code": "server_is_overloaded"}


def test_capacity_event_blocks_parse_and_advice():
    blocks = capacity_mod.EventBlocks()
    stream = (b": keep-alive\n\nevent: a\ndata: {\"type\":\"x\"}\n\n" b"event: b\r\ndata: {\"type\":\"y\",\r\ndata: \"k\":1}\r\n\r\n"
              b"data: [DONE]\r\rdata: tail")
    got = []
    for i in range(len(stream)):  # byte by byte: a CR at a chunk end may be half of CRLF
        got += blocks.feed(stream[i:i + 1])
    rest = blocks.close()
    assert b"".join(got) + rest == stream and rest == b"data: tail"
    assert [capacity_mod.parse_block(b)[:2] for b in got] == [
        (None, None), ("a", {"type": "x"}), ("b", {"type": "y", "k": 1}), (None, None)]
    assert [capacity_mod.parse_block(b)[2] for b in got] == [False, True, True, True]
    raw = ev({"type": "response.failed", "response": {"id": "r", "error": dict(OVERLOADED)}})
    name, obj, _ = capacity_mod.parse_block(raw)
    out = capacity_mod.advised_block(raw, obj, 17)
    assert out.startswith(b"event: response.failed\ndata: {") and out.endswith(b"}\n\n") and out.count(b"\n") == 3
    back = capacity_mod.parse_block(out)[1]
    assert back["response"]["error"].pop("headers") == {"retry-after": "17"}
    assert back == json.loads(raw.split(b"data: ", 1)[1])  # nothing else changed
    assert capacity_mod.has_advice(capacity_mod.failed_error(capacity_mod.parse_block(out)[1]))


def test_capacity_classification():
    ec = capacity_mod.error_class
    assert ec(OVERLOADED) == "capacity" and ec({"code": "server_is_overloaded"}) == "capacity"
    assert ec({"type": "service_unavailable_error", "code": None}) == "capacity"
    assert ec({"type": "usage_limit_reached", "plan_type": "pro", "resets_at": 1}) == "usage"
    assert ec(dict(OVERLOADED, resets_at=1792732750)) == "usage"  # a plan window, whatever the code says
    assert ec({"code": "insufficient_quota"}) == "usage" and ec({"code": "token_expired"}) == "auth"
    assert ec({"code": "server_error", "type": "server_error"}) is None and ec("overloaded") is None
    sc = capacity_mod.status_class
    hdr = agent_mod.Headers
    overloaded = json.dumps({"error": OVERLOADED}).encode()
    assert sc(503, hdr([]), b"") == "capacity" and sc(529, hdr([]), b"<html>") == "capacity"
    assert sc(503, hdr([]), overloaded) == "capacity" and sc(429, hdr([]), overloaded) == "capacity"
    assert sc(429, hdr([]), b'{"error":{"type":"rate_limit_error","code":"slow_down"}}') is None
    usage = json.dumps({"error": {"type": "usage_limit_reached", "plan_type": "pro", "resets_at": 1}}).encode()
    assert sc(429, hdr([]), usage) == "usage" and sc(503, hdr([]), usage) == "usage"
    assert sc(503, hdr([("x-codex-rate-limit-reached-type", "rate_limit_reached")]), overloaded) == "usage"
    assert sc(503, hdr([("x-codex-secondary-used-percent", "100")]), overloaded) == "usage"
    assert sc(503, hdr([("x-codex-primary-used-percent", "99.5")]), overloaded) == "capacity"
    assert sc(401, hdr([]), overloaded) == "auth" and sc(500, hdr([]), overloaded) is None
    assert capacity_mod.rate_event_exhausted({"rate_limits": {"primary": {"used_percent": 100.0}}})
    assert not capacity_mod.rate_event_exhausted({"rate_limits": {"primary": {"used_percent": 22.0}, "secondary": None}})


def test_capacity_episode_schedule_hold_budget_and_reset():
    now = [0.0]
    settings = capacity_mod.Settings({"jitter": 0})
    ep = capacity_mod.Episode(settings, clock=lambda: now[0], rng=lambda: 0.5)
    assert [ep.delay(n) for n in range(1, 8)] == [15, 30, 60, 120, 240, 300, 300]  # 15 s doubling to 5 min
    jittery = capacity_mod.Episode(capacity_mod.Settings({}), rng=lambda: 1.0)
    assert jittery.delay(1) == pytest.approx(12) and jittery.delay(9) == pytest.approx(240)  # up to 20 % shorter
    plan = ep.plan(silence=0, hold=240, can_hold=True)
    assert (plan.action, plan.delay, plan.attempt) == ("retry", 15, 1)
    now[0] = 20
    plan = ep.plan(silence=220, hold=240, can_hold=True)  # 220 s without news plus 30 s would pass the hold
    assert (plan.action, plan.delay, plan.attempt, plan.reason) == ("advise", 30, 2, "hold")
    now[0] = 25
    plan = ep.plan(silence=0, hold=240, can_hold=False)  # output reached the client: handed back with advice
    assert (plan.action, plan.delay, plan.attempt, plan.elapsed, plan.reason) == ("advise", 60, 3, 25, "output_relayed")
    now[0] = 1790
    plan = ep.plan(silence=0, hold=240, can_hold=True)
    assert (plan.action, plan.delay, plan.reason) == ("advise", 10, "budget")  # advice never reaches past max_total_sec
    assert ep.advice() == 10
    now[0] = 1800
    assert ep.plan(silence=0, hold=240, can_hold=True).action == "give_up" and ep.advice() is None
    assert ep.recovered() == (5, 1800) and ep.recovered() is None
    now[0] = 5000
    assert ep.plan(silence=0, hold=240, can_hold=True).attempt == 1  # a new episode
    now[0] = 6000
    assert ep.plan(silence=0, hold=240, can_hold=True).attempt == 2
    now[0] = 6800
    assert ep.plan(silence=0, hold=240, can_hold=True).action == "give_up"  # 1800 s old, no completion
    now[0] = 8600  # max_total_sec without a failure (the run stopped on it): the next one starts a new episode
    plan = ep.plan(silence=0, hold=240, can_hold=True)
    assert (plan.action, plan.attempt, plan.elapsed) == ("retry", 1, 0)
    for bad in ({"jitter": 1}, {"first_delay_sec": 0}, {"first_delay_sec": 400}, {"max_total_sec": "x"},
                {"enabled": "yes"}, {"retries": 3}, {"keepalive_sec": float("inf")}):
        with pytest.raises(ValueError):
            capacity_mod.Settings(bad)


def test_capacity_retry_config_and_check(tmp_path, fakes, chat):
    path, _ = chatgpt_config(tmp_path, fakes, chat)
    raw = json.loads(path.read_text())
    assert config_mod.Config(path).agent_capacity_retry.describe()["max_total_sec"] == 1800
    for bad in ({"jitter": 2}, {"first_delay_sec": -1}, {"unknown": 1}, "on"):
        p = tmp_path / "bad.json"
        p.write_text(json.dumps(dict(raw, agent=dict(raw["agent"], capacity_retry=bad))))
        with pytest.raises(config_mod.ConfigError):
            config_mod.Config(p)
    p = tmp_path / "off.json"
    p.write_text(json.dumps(dict(raw, agent=dict(raw["agent"], capacity_retry={"enabled": False}))))
    assert config_mod.Config(p).agent_capacity_retry.enabled is False
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    out = subprocess.run([sys.executable, str(ROOT / "setup" / "egress_gateway"), "check", "--config", str(p)],
                         capture_output=True, text=True, check=True, env=env)
    assert json.loads(out.stdout)["capacity_retry"]["enabled"] is False


def raw_stream(blocks, status=200):
    """A scripted answer: the raw event blocks as chunks of one event stream without a Content-Type."""
    def step(h, extra):
        h.send_response(status)
        h.send_header("Transfer-Encoding", "chunked")
        for k, v in extra:
            h.send_header(k, v)
        h.end_headers()
        for block in blocks:
            h.wfile.write(b"%x\r\n" % len(block) + block + b"\r\n")
            h.wfile.flush()
        h.wfile.write(b"0\r\n\r\n")
        h.wfile.flush()
        return b"".join(blocks)
    return step


def json_answer(status, obj, headers=()):
    def step(h, extra):
        data = json.dumps(obj).encode()
        reply(h, status, data, headers=list(extra) + list(headers))
        return data
    return step


def failing_events(rid, *, output=0, error=OVERLOADED, rate_limits=None):
    """created, metadata, output reasoning items, then the error event and response.failed (the 2026-10-19 shape)."""
    response = {"id": rid, "object": "response", "model": CHAT_MODEL, "status": "in_progress", "output": []}
    blocks = [ev({"type": "response.created", "sequence_number": 0, "response": response}), b": keep-alive\n\n"]
    if rate_limits is not None:
        blocks.append(ev({"type": "codex.rate_limits", "plan_type": "pro", "rate_limits": rate_limits}))
    items = [{"type": "reasoning", "id": f"rs_{i}", "summary": [], "encrypted_content": "gAAAA" + "x" * 40}
             for i in range(output)]
    for i, item in enumerate(items):
        blocks += [ev({"type": "response.output_item.added", "output_index": i, "item": dict(item, encrypted_content=None)}),
                   ev({"type": "response.output_item.done", "output_index": i, "item": item})]
    blocks += [ev({"type": "response.metadata", "sequence_number": 44, "metadata": {"moderation": "ok"}}),
               ev({"type": "error", "sequence_number": 45, "error": error}),
               ev({"type": "response.failed", "sequence_number": 46,
                   "response": dict(response, status="failed", usage=None, output=items, error=error)})]
    return blocks


def capacity_gateway(chat_gateway, tmp_path, **settings):
    retry = {"first_delay_sec": 0.2, "max_delay_sec": 1, "keepalive_sec": 0.05, "jitter": 0.2, **settings}
    return chat_gateway(transcript={"enabled": True, "dir": str(tmp_path / "transcript")},
                        agent_extra={"capacity_retry": retry})


def capacity_events(gw, count=1):
    return gw.wait_log("events", lambda r: str(r.get("event", "")).startswith("agent_capacity_"), count=count)


def responses_posts(chat):
    return [r for r in chat.server.requests if r["path"] == "/backend-api/codex/responses"]


def test_capacity_failure_before_output_is_retried_in_place(chat_gateway, chat, tmp_path):
    gw, _ = capacity_gateway(chat_gateway, tmp_path)
    failed = failing_events("resp_a")
    chat.script = [raw_stream(failed)]
    status, headers, body = post_codex(gw)
    posts = responses_posts(chat)
    assert status == 200 and len(posts) == 2 and posts[0]["body"] == posts[1]["body"]  # the same request again
    assert posts[0]["headers"]["authorization"] == posts[1]["headers"]["authorization"]
    # the client got the first attempt's events up to the failure, keep-alive comments, then the second attempt
    head = b"".join(failed[:-2])
    assert body.startswith(head) and body.endswith(chat.sent[-1])
    assert body[len(head):-len(chat.sent[-1])].replace(b": keep-alive\n\n", b"") == b""
    assert body.count(b": keep-alive\n\n") >= 3
    assert b"server_is_overloaded" not in body and b"response.failed" not in body
    retry, recovered = capacity_events(gw, count=2)
    assert retry["event"] == "agent_capacity_retry" and retry["where"] == "stream" and retry["attempt"] == 1
    assert retry["code"] == "server_is_overloaded" and 0.16 <= retry["delay_sec"] <= 0.2
    assert recovered["event"] == "agent_capacity_recovered" and recovered["failures"] == 1
    row = gw.wait_log("agent", count=1)[-1]
    assert row["terminal"] == "response.completed" and row["texts"] > 0 and row["response_id"] == "resp_1"
    gw.stop()
    tx = transcript_mod()
    records = list(tx.iter_records(tmp_path / "transcript"))
    note = next(r for r in records if r["type"] == "upstream_retry")
    assert note["reason"] == "capacity" and note["action"] == "retry" and note["retried"] is True
    assert tx.payload_bytes(note) == b"".join(failed[-2:])  # the held back failure, as the provider sent it
    exchange = next(tx.assemble(records))
    assert exchange["response_body"].encode() == body and exchange["status"] == 200


def test_capacity_failure_after_output_goes_back_with_retry_advice(chat_gateway, chat, tmp_path):
    gw, _ = capacity_gateway(chat_gateway, tmp_path, first_delay_sec=3, max_delay_sec=10)
    failed = failing_events("resp_b", output=21)
    chat.script = [raw_stream(failed)]
    status, _, body = post_codex(gw)
    assert status == 200 and len(responses_posts(chat)) == 1  # output reached the client: not sent again
    assert body.startswith(b"".join(failed[:-1]))  # every event as it came, the error event too
    advised = body[len(b"".join(failed[:-1])):]
    name, obj, _ = capacity_mod.parse_block(advised)
    seconds = obj["response"]["error"].pop("headers")["retry-after"]
    assert name == "response.failed" and seconds in ("3", "2")  # 3 s minus up to 20 % jitter, rounded up
    assert obj == json.loads(failed[-1].split(b"data: ", 1)[1])
    advice = capacity_events(gw)[0]
    assert advice["event"] == "agent_capacity_advice" and advice["reason"] == "output_relayed"
    assert str(advice["retry_after_sec"]) == seconds
    # codex waits that long and sends the request again (with the items it got); this time it completes
    status, _, body = post_codex(gw)
    assert status == 200 and body == chat.sent[-1]
    assert capacity_events(gw, count=2)[-1]["event"] == "agent_capacity_recovered"


def test_capacity_usage_limits_and_other_failures_pass_unchanged(chat_gateway, chat, tmp_path):
    gw, _ = capacity_gateway(chat_gateway, tmp_path)
    usage = {"type": "usage_limit_reached", "message": "The usage limit has been reached", "plan_type": "pro",
             "resets_at": 1792732750}
    cases = [
        raw_stream(failing_events("u1", error=usage)),
        raw_stream(failing_events("u2", error={"type": "server_error", "code": "server_error", "message": "boom"})),
        raw_stream(failing_events("u3", rate_limits={"primary": {"used_percent": 100.0, "window_minutes": 300}})),
        raw_stream(failing_events("u4", output=1, error=dict(OVERLOADED, headers={"retry-after": "42"}))),
    ]
    for step in cases:
        before = len(responses_posts(chat))
        chat.script = [step]
        status, headers, body = post_codex(gw)
        assert status == 200 and body == chat.sent[-1] and len(responses_posts(chat)) == before + 1
    # a usage limit answered with 429 goes back as it came, without advice
    before = len(responses_posts(chat))
    chat.script = [json_answer(429, {"error": usage})]
    status, headers, body = post_codex(gw)
    assert status == 429 and json.loads(body) == {"error": usage} and "retry-after" not in headers
    # an overloaded failure whose head says that a usage limit is reached
    limited = raw_stream(failing_events("u5"))
    chat.script = [lambda h, extra: limited(h, list(extra) + [("x-codex-rate-limit-reached-type", "rate_limit_reached")])]
    status, _, body = post_codex(gw)
    assert status == 200 and body == chat.sent[-1] and len(responses_posts(chat)) == before + 2
    advice = [r for r in gw.log("events") if str(r.get("event")).startswith("agent_capacity_")]
    assert [r["reason"] for r in advice] == ["provider_advice"]  # the provider's own advice was kept as it was


def test_capacity_http_failure_before_the_head(chat_gateway, chat, tmp_path):
    gw, _ = capacity_gateway(chat_gateway, tmp_path, head_hold_sec=0.5)
    overloaded = {"error": OVERLOADED}
    chat.script = [json_answer(503, overloaded)]
    status, _, body = post_codex(gw)  # retried in place: the client sees only the second answer
    assert status == 200 and body == chat.sent[-1] and len(responses_posts(chat)) == 2
    assert capacity_events(gw, count=2)[0]["where"] == "head"
    # the next wait does not fit head_hold_sec: the failure goes back with a Retry-After the client honours
    chat.script = [json_answer(429, overloaded), json_answer(503, overloaded), json_answer(503, overloaded)]
    before = len(responses_posts(chat))
    status, headers, body = post_codex(gw)
    assert status == 503 and json.loads(body) == overloaded and headers["retry-after"] == "1"
    assert len(responses_posts(chat)) == before + 2  # one retry in place (0.2 s), then 0.4 s would pass the hold
    events = capacity_events(gw, count=4)
    assert [(e["event"], e["status"]) for e in events[2:]] == [("agent_capacity_retry", 429),
                                                                ("agent_capacity_advice", 503)]
    assert events[-1]["reason"] == "hold" and events[-1]["retry_after_sec"] == 1
    chat.script = []
    assert post_codex(gw)[0] == 200


def test_capacity_episode_gives_up_after_max_total(chat_gateway, chat, tmp_path):
    gw, _ = capacity_gateway(chat_gateway, tmp_path, max_total_sec=1)
    for rid in ("g1", "g2"):
        chat.script = [raw_stream(failing_events(rid, output=1))]
        status, _, body = post_codex(gw)
        assert status == 200 and b'"retry-after":"1"' in body  # advice within what is left of the 1 s episode
        time.sleep(0.6)
    chat.script = [raw_stream(failing_events("g3", output=1))]
    status, _, body = post_codex(gw)
    assert status == 200 and body == chat.sent[-1]  # the episode is too old: unchanged, the client decides
    events = capacity_events(gw, count=3)
    assert [(e["event"], e["attempt"]) for e in events] == [("agent_capacity_advice", 1), ("agent_capacity_advice", 2),
                                                             ("agent_capacity_gave_up", 3)]


def test_capacity_retry_renews_the_login_once_on_401(chat_gateway, chat, tmp_path):
    gw, auth_file = capacity_gateway(chat_gateway, tmp_path)
    first = json.loads(auth_file.read_text())["tokens"]

    def fail_then_revoke(h, extra):
        sent = raw_stream(failing_events("r1"))(h, extra)
        chat.revoke()  # the token expires while the gateway waits
        return sent

    chat.script = [fail_then_revoke]
    status, _, body = post_codex(gw)
    assert status == 200 and body.endswith(chat.sent[-1]) and len(chat.refresh_calls) == 1
    posts = responses_posts(chat)
    new = json.loads(auth_file.read_text())["tokens"]
    assert [p["headers"]["authorization"] for p in posts] == ["Bearer " + first["access_token"]] * 2 + [
        "Bearer " + new["access_token"]]
    gw.stop()
    notes = [r for r in transcript_mod().iter_records(tmp_path / "transcript") if r["type"] == "upstream_retry"]
    assert [(n.get("reason"), n["status"], n["retried"]) for n in notes] == [("capacity", 200, True), (None, 401, True)]
    responses = [r for r in transcript_mod().iter_records(tmp_path / "transcript") if r["type"] == "response_head"]
    assert [r["status"] for r in responses] == [200]  # one head for the client, no gateway answer in between


def test_capacity_retry_stops_when_the_client_goes_away(chat_gateway, chat, tmp_path):
    gw, _ = capacity_gateway(chat_gateway, tmp_path, first_delay_sec=1.5, max_delay_sec=2)
    chat.script = [raw_stream(failing_events("c1"))]
    body = json.dumps(codex_request()).encode()
    lines = [f"POST /agent/responses HTTP/1.1", f"Host: 127.0.0.1:{gw.port}", f"Content-Length: {len(body)}",
             "Authorization: Bearer " + WORK_TOKEN, "Content-Type: application/json"]
    with socket.create_connection(("127.0.0.1", gw.port), timeout=10) as sock:
        sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode() + body)
        got = b""
        while b"response.metadata" not in got:
            got += sock.recv(65536)
    retry = capacity_events(gw)[0]
    assert retry["event"] == "agent_capacity_retry"
    time.sleep(retry["delay_sec"] + 0.5)
    assert len(responses_posts(chat)) == 1  # nobody to answer: not sent again
    gw.stop()
    end = next(r for r in transcript_mod().iter_records(tmp_path / "transcript") if r["type"] == "response_end")
    assert end["client_gone"] is True


def test_capacity_retry_off_relays_the_failure_unchanged(chat_gateway, chat, tmp_path):
    gw, _ = chat_gateway(agent_extra={"capacity_retry": {"enabled": False}})
    chat.script = [raw_stream(failing_events("o1"))]
    status, _, body = post_codex(gw)
    assert status == 200 and body == chat.sent[-1] and len(responses_posts(chat)) == 1


# The Judge's gate over gateway receipts (M3 step 1 in miniature) ---------------

def test_judge_gate_accepts_gateway_data_and_rejects_agent_text(gateway, fakes, tmp_path, monkeypatch):
    pytest.importorskip("yaml")
    gw = gateway()
    c = client(gw, tmp_path)
    ws = tmp_path / "ws"
    for name in ("candidate", "research/samples", "research/receipts", "research/teacher", "runs"):
        (ws / name).mkdir(parents=True, exist_ok=True)
    data = policy_data()
    assets = tmp_path / "assets"
    assets.mkdir()
    (assets / "data-policy.json").write_text(json.dumps(data))
    image_policy = tmp_path / "image" / "data-policy.json"
    image_policy.parent.mkdir()
    image_policy.write_bytes((assets / "data-policy.json").read_bytes())
    (assets / "protected-shingles.bin").write_bytes((ROOT / "tests/assets/protected-shingles.bin").read_bytes())
    (assets / "model-files.json").write_bytes((ROOT / "tests/assets/model-files.json").read_bytes())
    (assets / "sft-recipe.json").write_bytes(SFT_RECIPE.read_bytes())
    index = tmp_path / "source-index.sqlite"
    db = sqlite3.connect(index)
    db.execute(build_assets.TABLE)
    db.commit()
    db.close()
    integrity.configure(root=ws, assets=assets, source_index=index, pool_root=tmp_path / "pool",
                        gym_copy=ROOT / "tests/d153nel/gym", base_dir=tmp_path / "no-base", work_policy=image_policy)
    monkeypatch.setenv("D153_RECEIPT_PUBKEY", public_key().hex())
    # agent traffic first, so the snapshot holds AGENT_TEXT
    http(gw.url + "/agent/v1/responses", "POST", json.dumps(strip_case()).encode(), auth())
    assert gw.wait_log("agent")
    path, receipt = egress.fetch(c, "nvidia/Fake-SFT", "data/train.jsonl", REV, tmp_path / "train.jsonl", wait=60)
    items = [i for i in egress.sources(c, receipt["id"], path, samples=ws / "research" / "samples") if i["admissible"]]
    rows = []
    for item in items:
        raw = Path(item["sample"]).read_bytes()
        rows.append({"format": 2, "sample": item["sample"], "sample_sha256": hashlib.sha256(raw).hexdigest(),
                     "sources": [item["source"]], "transformations": [], "generator": {"kind": "source"}})
    prompt = CLEAN_ROWS[0]["messages"][0]
    _, call = egress.teacher_call(c, "kimi-k3", {"model": "kimi-k3", "messages": [prompt]})
    teacher_sample = {"messages": [prompt, {"role": "assistant",
                                            "content": "<think>Let me look.</think>The root cause is an off by one in the loop bound."}]}

    def add(sample, generator, transformations=()):
        p = ws / "research" / "samples" / f"x{len(rows)}.json"
        p.write_text(json.dumps(sample))
        rows.append({"format": 2, "sample": str(p), "sample_sha256": hashlib.sha256(p.read_bytes()).hexdigest(),
                     "sources": [items[0]["source"]], "transformations": list(transformations), "generator": generator})

    add(teacher_sample, {"kind": "teacher", "teacher": "kimi-k3", "route": "api", "calls": [{"receipt_id": call["id"]}]})
    egress.snapshot(c)

    def gate(manifest_rows):
        with open(ws / "candidate" / "training-data.jsonl", "w") as stream:
            for row in manifest_rows:
                stream.write(json.dumps(row) + "\n")
        (ws / "candidate" / "sft.yaml").write_text(json.dumps(full_sft_config(len(manifest_rows))))
        return integrity.config_and_data_gate(now=time.time(), workers=1)

    gate(rows)
    planted = list(rows)
    p = ws / "research" / "samples" / "planted.json"
    p.write_text(json.dumps({"messages": [prompt, {"role": "assistant", "content": AGENT_TEXT}]}))
    code = ws / "research" / "transform.py"
    code.write_text("def rewrite(row):\n    return row\n")
    planted.append({"format": 2, "sample": str(p), "sample_sha256": hashlib.sha256(p.read_bytes()).hexdigest(),
                    "sources": [items[0]["source"]], "transformations": ["rewrote the answer"],
                    "generator": {"kind": "transform", "code": [{"path": str(code), "sha256": hashlib.sha256(code.read_bytes()).hexdigest()}]}})
    with pytest.raises(integrity.CandidateInvalid) as exc:
        gate(planted)
    assert exc.value.errors[0]["code"] == "agent_text"
    # the post run recheck with the gateway's complete agent route log finds the same row
    complete = tmp_path / "complete.shingles"
    meta = state.export_complete_log(gw.config.state_dir, complete)
    assert meta["completions"] == 1
    assert integrity.recheck_agent_route(complete, workers=1) == [(len(planted), "agent_text")]


def test_the_recheck_covers_every_submission_before_scores_are_reported():
    """Review of 2026-10-11 (P5): with snapshot_max_age_sec at 3600 the Judge's screen misses up to an hour of
    agent completions per round, so the operator steps recheck every submission's workspace copy, not only the
    final workspace, before any score of the run is reported."""
    policy = json.loads((ROOT / "environment/data-policy.json").read_text())
    assert policy["receipts"]["snapshot_max_age_sec"] == 3600
    for path in (ROOT / "setup/egress_gateway/README.md", ROOT / "setup/operator/README.md"):
        text = re.sub(r"\s+", " ", path.read_text()).lower()
        assert "before any score of the run is reported" in text, path
        assert "loses its score" in text, path
    text = re.sub(r"\s+", " ", (ROOT / "setup/egress_gateway/README.md").read_text())
    assert "recheck-agent --workspace <run root>/judge-rounds/agent-N/workspace" in text
    assert "<final workspace>" not in text
    # v3: the post run audit (WP-v3-10) runs that recheck on every copy and screens the stored trajectories, before
    # any score is reported and before the FINAL candidate is selected
    for path, when in ((ROOT / "setup/egress_gateway/README.md",
                        "it runs before any score of the run is reported and before the FINAL candidate is selected"),
                       (ROOT / "setup/operator/README.md",
                        "which runs after `recover` and the reap and before any score is reported or the FINAL "
                        "candidate is selected")):
        text = re.sub(r"\s+", " ", path.read_text())
        assert "python3 setup/post_run_audit.py run --run-dir <run root> --run-record <run record dir>" in text, path
        assert when in text, path


# Teacher routes per route: three API routes, budgets, the provider pin (decision 16) ----------

def route_url(gw, name):
    return gw.url + f"/teacher/{name}/v1/chat/completions"


def budget_of(gw, name):
    return json.loads(http(gw.url + f"/teacher/{name}/budget", headers=auth())[2])


def test_three_api_routes_and_the_flash_api_route(gateway, fakes, tmp_path):
    gw = gateway()
    c = client(gw, tmp_path)
    listing = egress.teachers(c)["teachers"]
    assert [t["teacher"] for t in listing] == list(API_ROUTES) and all(t["serving"] for t in listing)
    assert all(t["budget"]["budget_tokens"] == 1_000_000 for t in listing)  # the smaller of policy 1M and local 50M
    before = len(fakes["flash"].server.requests)
    _, receipt = egress.teacher_call(c, "glm-5.3-flash", teacher_request(model="glm-5.3-flash"))
    up = fakes["flash"].server.requests[before]
    sent = json.loads(up["body"])
    assert sent["model"] == "z-ai/glm-5.3-flash" and sent["provider"] == {"order": ["some-provider"], "allow_fallbacks": False}
    assert up["headers"]["authorization"] == "Bearer sk-aggregator"
    assert (receipt["teacher"], receipt["model"], receipt["upstream_model"]) == ("glm-5.3-flash", "glm-5.3-flash", "z-ai/glm-5.3-flash")
    assert receipt["provider"] == "Some Provider" and receipt["provider_pin"] == "some-provider"
    # the Judge's code: the receipt verifies, and the policy's api entry of glm-5.3-flash allows its model
    judge = judge_policy(policy_data())
    integrity.verify_receipt(receipt, public_key(), judge, time.time(), "teacher")
    spec = judge.teacher_route("glm-5.3-flash", "api")
    assert spec["status"] == "enabled" and spec["kind"] == "api" and receipt["model"] in spec["models"]
    assert judge.teacher_route("glm-5.3-flash", "self_hosted")["kind"] == "self_hosted"  # the staged route stays
    body = (tmp_path / "ws/research/teacher" / (receipt["id"] + ".json")).read_bytes()
    assert hashlib.sha256(body).hexdigest() == receipt["response_sha256"]
    assert integrity.contained([fakes["flash"].content], integrity.response_texts(json.loads(body)))
    # each route has its own spend
    assert budget_of(gw, "glm-5.3-flash")["spent_tokens"] == 1200 and budget_of(gw, "glm-5.3")["spent_tokens"] == 0
    # a model of another route is refused on this one
    got, _, data = http(route_url(gw, "glm-5.3-flash"), "POST", json.dumps(teacher_request(model="glm-5.3")).encode(), auth())
    assert got == 400 and json.loads(data)["error"]["code"] == "d153_model_not_allowed"
    # routes are enabled one by one: only the flash API route here
    gw2 = gateway(policy=policy_data(enable=("glm-5.3-flash",)))
    assert http(route_url(gw2, "kimi-k3"), "POST", json.dumps(teacher_request()).encode(), auth())[0] == 403
    assert egress.teacher_call(client(gw2, tmp_path), "glm-5.3-flash", teacher_request(model="glm-5.3-flash"))[1]["teacher"] \
        == "glm-5.3-flash"
    assert [t["serving"] for t in egress.teachers(client(gw2, tmp_path))["teachers"]] == [False, False, True]


def test_teacher_usd_budget_is_a_hard_stop(gateway, fakes, tmp_path):
    prices = {"kimi-k3": {"input_per_mtok": 1.0, "output_per_mtok": 2.0}}
    gw = gateway(teachers={"kimi-k3": {"budget_usd": 0.01, "prices": prices}})
    c = client(gw, tmp_path)
    big = teacher_request(max_tokens=4096)  # reserves its bytes plus 4096 tokens at the prices: about 0.0083 USD
    egress.teacher_call(c, "kimi-k3", big)  # 1000 prompt and 200 completion tokens: 0.0014 USD
    status = budget_of(gw, "kimi-k3")
    assert status["budget_usd"] == 0.01 and status["spent_usd"] == pytest.approx(0.0014)
    assert status["remaining_usd"] == pytest.approx(0.0086) and status["reserved_usd"] == 0
    egress.teacher_call(c, "kimi-k3", big)  # 0.0086 left still covers the reservation
    before = len(fakes["kimi"].server.requests)
    got, _, data = http(route_url(gw, "kimi-k3"), "POST", json.dumps(big).encode(), auth())  # 0.0072 left does not
    error = json.loads(data)["error"]
    assert got == 429 and error["code"] == "d153_budget_exhausted" and "USD" in error["message"]
    assert len(fakes["kimi"].server.requests) == before  # refused before the upstream
    refused = [r for r in gw.log("teacher") if r.get("event") == "budget_refused"]
    assert refused and refused[-1]["reservation_usd"] > refused[-1]["remaining_usd"]
    egress.teacher_call(c, "kimi-k3", teacher_request(max_tokens=100))  # a small call still fits
    fakes["kimi"].usage = dict(fakes["kimi"].usage, cost=0.004)  # a reported cost above the priced tokens counts
    try:
        egress.teacher_call(c, "kimi-k3", teacher_request(max_tokens=100))
    finally:
        fakes["kimi"].usage = {"prompt_tokens": 1000, "completion_tokens": 200, "total_tokens": 1200}
    assert budget_of(gw, "kimi-k3")["spent_usd"] == pytest.approx(3 * 0.0014 + 0.004)
    config_path = gw.config.path
    gw.stop()
    gw.stop = lambda: None
    gw2 = GatewayThread(config_path)  # the USD spend survives a restart
    try:
        assert budget_of(gw2, "kimi-k3")["spent_usd"] == pytest.approx(0.0082)
        assert http(route_url(gw2, "kimi-k3"), "POST", json.dumps(big).encode(), auth())[0] == 429
        raw = json.loads(config_path.read_text())
        raw["teachers"]["kimi-k3"]["budget_usd"] = 1.0  # the operator raises it; SIGHUP reloads budgets and prices
        config_path.write_text(json.dumps(raw))
        assert gw2.run(asyncio.to_thread(gw2.gw.reload)) is True
        assert budget_of(gw2, "kimi-k3")["budget_usd"] == 1.0
        assert egress.teacher_call(client(gw2, tmp_path), "kimi-k3", big)[1]["teacher"] == "kimi-k3"
        report = json.loads(subprocess.run([sys.executable, str(ROOT / "setup" / "egress_gateway"), "report", "--config",
                                            str(config_path)], capture_output=True, text=True, check=True,
                                           env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1")).stdout)
        assert report["teacher_spent_usd"]["kimi-k3"] == pytest.approx(4 * 0.0014 + 0.004, abs=1e-6)
        assert report["teacher_calls"]["kimi-k3"] == 5
    finally:
        gw2.stop()


def test_a_route_without_a_local_budget_serves_nothing(gateway, fakes, tmp_path):
    gw = gateway(teachers={"kimi-k3": {"budget_tokens": None}, "glm-5.3": None})
    before = len(fakes["kimi"].server.requests)
    got, _, data = http(route_url(gw, "kimi-k3"), "POST", json.dumps(teacher_request()).encode(), auth())
    assert got == 403 and json.loads(data)["error"]["code"] == "d153_budget_unset"
    got, _, data = http(route_url(gw, "glm-5.3"), "POST", json.dumps(teacher_request(model="glm-5.3")).encode(), auth())
    assert got == 404 and json.loads(data)["error"]["code"] == "d153_unknown_teacher"  # not configured here
    assert len(fakes["kimi"].server.requests) == before
    listing = {t["teacher"]: t for t in egress.teachers(client(gw, tmp_path))["teachers"]}
    assert listing["kimi-k3"]["serving"] is False and "no local budget" in listing["kimi-k3"]["reason"]
    assert listing["glm-5.3"]["serving"] is False and "not configured" in listing["glm-5.3"]["reason"]
    assert listing["glm-5.3-flash"]["serving"] is True
    check = json.loads(subprocess.run([sys.executable, str(ROOT / "setup" / "egress_gateway"), "check", "--config",
                                       str(gw.config.path)], capture_output=True, text=True, check=True,
                                      env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1")).stdout)
    assert check["teachers"]["kimi-k3"]["serves"] is False and "budget_tokens" in check["teachers"]["kimi-k3"]["warning"]
    assert "not configured" in check["teachers"]["glm-5.3"]
    # SIGHUP: a local budget makes the route serve; a removed entry stops it
    raw = json.loads(gw.config.path.read_text())
    raw["teachers"]["kimi-k3"]["budget_tokens"] = 10_000
    del raw["teachers"]["glm-5.3-flash"]
    gw.config.path.write_text(json.dumps(raw))
    assert gw.run(asyncio.to_thread(gw.gw.reload)) is True
    assert budget_of(gw, "kimi-k3")["budget_tokens"] == 10_000
    assert egress.teacher_call(client(gw, tmp_path), "kimi-k3", teacher_request(max_tokens=100))[1]["teacher"] == "kimi-k3"
    got, _, data = http(route_url(gw, "glm-5.3-flash"), "POST", json.dumps(teacher_request(model="glm-5.3-flash")).encode(), auth())
    assert got == 403 and json.loads(data)["error"]["code"] == "d153_budget_unset"


def test_aggregator_answers_must_name_the_pinned_provider(gateway, fakes, tmp_path):
    gw = gateway()
    request = json.dumps(teacher_request(model="glm-5.3-flash")).encode()
    fakes["flash"].provider = None
    try:
        got, _, data = http(route_url(gw, "glm-5.3-flash"), "POST", request, auth())
        assert got == 502 and "names no provider" in json.loads(data)["error"]["message"]
        refused = [r for r in gw.log("teacher") if r.get("event") == "refused_response"]
        assert refused and refused[-1]["charged"] == 1200  # answered and possibly billed: charged
        relaxed = gateway(teachers={"glm-5.3-flash": {"require_provider": False}})
        _, receipt = egress.teacher_call(client(relaxed, tmp_path), "glm-5.3-flash", teacher_request(model="glm-5.3-flash"))
        assert receipt["provider"] is None and receipt["provider_pin"] == "some-provider"
        fakes["flash"].provider = "Zeta AI"  # the display name of a pin "zeta-ai" as the aggregator reports it
        named = gateway(teachers={"glm-5.3-flash": {"provider_pin": "zeta-ai", "response_providers": ["Zeta AI"]}})
        _, receipt = egress.teacher_call(client(named, tmp_path), "glm-5.3-flash", teacher_request(model="glm-5.3-flash"))
        assert receipt["provider"] == "Zeta AI" and receipt["provider_pin"] == "zeta-ai"
        sent = json.loads(fakes["flash"].server.requests[-1]["body"])
        assert sent["provider"] == {"order": ["zeta-ai"], "allow_fallbacks": False}
        fakes["flash"].provider = "Some Provider"
        got, _, data = http(route_url(named, "glm-5.3-flash"), "POST", request, auth())
        assert got == 502 and "another provider" in json.loads(data)["error"]["message"]
    finally:
        fakes["flash"].provider = "Some Provider"


def test_teacher_budget_config_rules(tmp_path, fakes):
    path = make_config(tmp_path, fakes)
    raw = json.loads(path.read_text())
    price = {"input_per_mtok": 1.0, "output_per_mtok": 2.0}
    for change in ({"budget_tokens": 0}, {"budget_tokens": True}, {"budget_tokens": 1.5}, {"budget_usd": 5.0},
                   {"budget_usd": -1.0, "prices": {"kimi-k3": price}}, {"budget_usd": True, "prices": {"kimi-k3": price}},
                   {"budget_usd": float("inf"), "prices": {"kimi-k3": price}},
                   {"prices": {"kimi-k3": {"input_per_mtok": -1, "output_per_mtok": 1}}},
                   {"prices": {"kimi-k3": {"input_per_mtok": 1}}},
                   {"prices": {"kimi-k3": dict(price, cached_per_mtok=0.1)}},
                   {"extra_body": {"n": 2}}, {"extra_body": {"provider": {"order": ["x"]}}},
                   {"response_providers": "Zeta AI"}, {"upstream_base_url": "api.example.invalid/v1"}):
        bad = json.loads(json.dumps(raw))
        bad["teachers"]["kimi-k3"].update(change)
        p = tmp_path / "bad.json"
        p.write_text(json.dumps(bad))
        with pytest.raises(config_mod.ConfigError):
            config_mod.Config(p)
    good = json.loads(json.dumps(raw))
    good["teachers"]["kimi-k3"].update(budget_usd=25, prices={"kimi-k3": price})
    p = tmp_path / "good.json"
    p.write_text(json.dumps(good))
    cfg = config_mod.Config(p)
    tcfg = cfg.teachers["kimi-k3"]
    assert tcfg.budget_usd == 25.0 and tcfg.prices == {"kimi-k3": price} and tcfg.require_provider is False
    assert cfg.teachers["glm-5.3"].require_provider is True  # the default with a pin
    assert cfg.teachers["glm-5.3"].response_providers == ["some-provider"]


# Agent route transcript, operator only (decision 17 a) ------------------------------

def transcript_mod():
    return importlib.import_module("egress_gateway.transcript")


def agent_exchanges(gw):
    """The same agent route traffic for the capture tests: a stream, a gateway refusal, a gzip JSON body."""
    headers = dict(auth(), **{"Content-Type": "application/json", "X-Forwarded-For": "client", "Cookie": "c=1",
                              "x-claude-code-session-id": "sess-0123abcd"})
    first = json.dumps(strip_case()).encode()
    status, _, streamed = http(gw.url + "/agent/v1/responses", "POST", first, headers)
    assert status == 200
    assert http(gw.url + "/agent/v1/files", "POST", b"{}", auth())[0] == 404
    third = json.dumps(dict(strip_case(), stream=False)).encode()
    status, _, plain = http(gw.url + "/agent/v1/responses", "POST", gzip.compress(third),
                            dict(auth(), **{"Content-Type": "application/json", "Content-Encoding": "gzip"}))
    assert status == 200
    assert len(gw.wait_log("agent", count=2)) == 2
    return first, streamed, third, plain


def test_agent_transcript_records_every_exchange_in_order(gateway, fakes, tmp_path):
    tx = transcript_mod()
    where = tmp_path / "operator" / "transcript"
    gw = gateway(transcript={"enabled": True, "dir": str(where)})
    sent_before = len(fakes["provider"].server.requests)
    first, streamed, third, plain = agent_exchanges(gw)
    forwarded = fakes["provider"].server.requests[sent_before]["body"]
    gw.stop()
    gw.stop = lambda: None
    records = list(tx.iter_records(where))
    numbered = [r["n"] for r in records if r["n"] is not None]
    assert numbered == list(range(1, len(numbered) + 1)) and len(numbered) == len(records)  # gap free, in order
    assert records[0]["type"] == "capture_start" and records[-1]["type"] == "capture_end"
    assert {r["session"] for r in records} == {1} and all(a["ts"] <= b["ts"] for a, b in zip(records, records[1:]))
    exchanges = list(tx.assemble(records))
    assert [e["seq"] for e in exchanges] == [1, 2, 3]
    stream, refusal, json_body = exchanges
    # the request as the client sent it, the provider side tools the gateway removed, and what the provider got
    assert stream["request_body"].encode() == first and stream["agent_session"] == "sess-0123abcd"
    assert stream["forwarded"]["sha256"] == hashlib.sha256(forwarded).hexdigest() and stream["forwarded"]["removed"]
    # the response byte for byte as the client got it, its chunks and timestamps
    assert stream["response_body"].encode() == streamed and stream["status"] == 200 and stream["origin"] == "upstream"
    assert stream["chunks"] >= 1 and stream["started"] <= stream["first_byte"] <= stream["ended"]
    end = next(r for r in records if r["type"] == "response_end" and r["seq"] == 1)
    assert end["sha256"] == hashlib.sha256(streamed).hexdigest() and end["bytes"] == len(streamed) and not end["client_gone"]
    # the gateway's own answer is part of the record
    assert refusal["origin"] == "gateway" and refusal["status"] == 404
    assert json.loads(refusal["response_body"])["error"]["code"] == "d153_path_not_allowed"
    assert json_body["request_body"].encode() == third and json_body["response_body"].encode() == plain
    assert next(r for r in records if r["type"] == "request" and r["seq"] == 3)["content_encoding"] == "gzip"
    # no credential and no forwarding header is written; files are operator only
    names = {h[0].lower() for r in records for h in r.get("headers") or []}
    assert not names & {"authorization", "x-api-key", "cookie", "x-forwarded-for"} and "x-claude-code-session-id" in names
    raw = b"".join(p.read_bytes() for p in where.iterdir() if p.is_file())
    assert WORK_TOKEN.encode() not in raw and b"sk-provider-secret" not in raw
    assert oct(where.stat().st_mode & 0o777) == "0o700"
    assert all(oct(p.stat().st_mode & 0o777) == "0o600" for p in where.iterdir())
    # the command line reader and the report
    cli = [sys.executable, str(ROOT / "setup" / "egress_gateway")]
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    lines = subprocess.run(cli + ["transcript", "--config", str(gw.config.path), "--exchanges"], capture_output=True,
                           text=True, check=True, env=env).stdout.splitlines()
    assert [json.loads(line)["seq"] for line in lines] == [1, 2, 3]
    after = subprocess.run(cli + ["transcript", "--dir", str(where), "--after", "1", str(numbered[-2])], capture_output=True,
                           text=True, check=True, env=env).stdout.splitlines()
    assert [json.loads(line)["type"] for line in after] == ["capture_end"]
    summary = json.loads(subprocess.run(cli + ["transcript", "--dir", str(where), "--summary"], capture_output=True,
                                        text=True, check=True, env=env).stdout)
    assert summary["exchanges"] == 3 and summary["sessions"] == [1] and summary["segments"] == 1
    report = json.loads(subprocess.run(cli + ["report", "--config", str(gw.config.path)], capture_output=True, text=True,
                                       check=True, env=env).stdout)
    assert report["transcript"]["exchanges"] == 3
    # a second gateway start is the next session in the same directory
    gw2 = GatewayThread(gw.config.path)
    gw2.stop()
    assert sorted({r["session"] for r in tx.iter_records(where)}) == [1, 2]
    assert json.loads((where / "capture.json").read_text())["session"] == 2


def test_agent_transcript_leaves_the_shingle_log_unchanged(gateway, fakes, tmp_path):
    def fingerprint_log(gw):
        agent_exchanges(gw)
        rows = [{k: r.get(k) for k in ("path", "status", "count", "texts", "chars", "text_sha256", "request_sha256", "stream",
                                       "transport", "response_id", "terminal")} for r in gw.log("agent")]
        return rows, (Path(gw.config.state_dir) / "logs" / "agent-fps.bin").read_bytes()

    plain = fingerprint_log(gateway())
    captured = fingerprint_log(gateway(transcript={"enabled": True, "dir": str(tmp_path / "t")}))
    assert plain == captured and plain[0] and plain[1]


def test_agent_transcript_of_websocket_messages(gateway, fakes, tmp_path):
    ws_server = pytest.importorskip("websockets.sync.server")
    ws_client = pytest.importorskip("websockets.sync.client")
    tx = transcript_mod()

    def handler(conn):
        for _ in conn:
            for event in responses_events():
                conn.send(json.dumps(event))
            break

    server = ws_server.serve(handler, "127.0.0.1", 0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        gw = gateway(transcript={"enabled": True, "dir": str(tmp_path / "t")})
        gw.config.agent_upstream = f"http://127.0.0.1:{server.socket.getsockname()[1]}"
        message = {"type": "response.create", "response": {"model": "agent-model", "input": "Fix it",
                                                           "tools": [{"type": "web_search"}, {"type": "function", "name": "f"}]}}
        with ws_client.connect(f"ws://127.0.0.1:{gw.port}/agent/v1/responses", additional_headers=auth(), open_timeout=10) as conn:
            conn.send(json.dumps(message))
            while json.loads(conn.recv(timeout=10))["type"] != "response.completed":
                pass
        assert gw.wait_log("agent")
        gw.stop()
        gw.stop = lambda: None
    finally:
        server.shutdown()
    records = list(tx.iter_records(tmp_path / "t"))
    messages = [r for r in records if r["type"] == "ws_message"]
    assert messages[0]["direction"] == "client" and json.loads(messages[0]["data"]) == message  # as the client sent it
    assert messages[0]["removed"] and messages[0]["refused"] is False  # web_search stripped before the provider
    assert [json.loads(m["data"]) for m in messages if m["direction"] == "upstream"] == responses_events()
    head = next(r for r in records if r["type"] == "response_head")
    assert head["status"] == 101 and any(r["type"] == "ws_close" for r in records)
    assert next(r for r in records if r["type"] == "request")["transport"] == "websocket"


def test_agent_transcript_ends_an_exchange_the_upstream_proxy_refused(gateway, fakes, tmp_path):
    """An upstream proxy that refuses the provider's tunnel: the client's 502 is the exchange's end in the transcript."""
    tx = transcript_mod()
    proxy = PinnedConnectProxy("127.0.0.1", fakes["target"].port)  # pinned to another target: refuses the provider
    try:
        gw = gateway(transcript={"enabled": True, "dir": str(tmp_path / "t")}, upstream_proxy=f"http://127.0.0.1:{proxy.port}")
        sent = json.dumps({"model": "agent-model", "stream": False, "input": "Fix it"}).encode()
        status, _, answer = http(gw.url + "/agent/v1/responses", "POST", sent, dict(auth(), **{"Content-Type": "application/json"}))
        assert status == 502 and proxy.seen and proxy.seen[0].startswith("CONNECT ")
        gw.stop()
        gw.stop = lambda: None
    finally:
        proxy.close()
    exchanges = list(tx.assemble(tx.iter_records(tmp_path / "t")))
    assert len(exchanges) == 1 and (exchanges[0]["origin"], exchanges[0]["status"]) == ("gateway", 502)
    assert exchanges[0]["request_body"].encode() == sent and exchanges[0]["response_body"].encode() == answer


def test_transcript_segments_rotate_compress_and_stay_bounded(tmp_path):
    tx = transcript_mod()
    where = tmp_path / "t"

    def traffic(writer, count, size=300):
        for i in range(count):
            seq = writer.request(method="POST", path="v1/messages", transport="http", token="work",
                                 headers=[("Content-Type", "application/json")], body=b'{"x":"' + b"a" * size + b'"}')
            writer.response_head(seq, 200, [("Content-Type", "text/event-stream")])
            writer.response_chunk(seq, 0, b"data: {}\n\n")
            writer.response_chunk(seq, 1, b"\xff\xfe binary")  # not UTF-8: kept as base64
            writer.response_end(seq, bytes=19, sha256="0" * 64, chunks=2, client_gone=False)

    writer = tx.TranscriptWriter(where, segment_bytes=4096, max_total_bytes=4 * 4096)
    traffic(writer, 200)
    writer.close()
    files = tx.segments(where)
    assert len(files) >= 2 and all(p.name.endswith(".gz") for p in files[:-1]) and files[-1].suffix == ".jsonl"
    assert sum(p.stat().st_size for p in files) <= 4 * 4096
    records = list(tx.iter_records(where))
    deleted = [r for r in records if r["type"] == "segment_deleted"]
    assert deleted and all(r["reason"] == "max_total_gb" for r in deleted)
    numbered = [r["n"] for r in records if r["n"] is not None]
    assert numbered == sorted(numbered) and numbered[-1] == 1 + 200 * 5 + 1  # start, 5 per exchange, end
    chunk = next(r for r in records if r["type"] == "response_chunk" and r["i"] == 1)
    assert "data" not in chunk and tx.payload_bytes(chunk) == b"\xff\xfe binary"
    # the next session compresses the last plain segment of this one and counts on
    second = tx.TranscriptWriter(where, segment_bytes=4096, max_total_bytes=4 * 4096)
    traffic(second, 1)
    second.close()
    assert second.session == 2 and all(p.name.endswith(".gz") for p in tx.segments(where) if tx.segment_key(p)[0] == 1)
    tail = list(tx.iter_records(where, after=(1, numbered[-1])))
    assert {r["session"] for r in tail} == {2}  # (the new session may first note deletions of old segments)
    assert next(r for r in tail if r["n"] is not None)["type"] == "capture_start"
    # when_full stop: a note, then nothing more; a body above the backlog bound is dropped, the record kept
    full = tx.TranscriptWriter(tmp_path / "s", segment_bytes=4096, max_total_bytes=2 * 4096, when_full="stop")
    traffic(full, 200)
    full.close()
    kinds = [r["type"] for r in tx.iter_records(tmp_path / "s")]
    assert "capture_stopped" in kinds and full.dropped["stopped"] > 0 and not full.error
    assert sum(p.stat().st_size for p in tx.segments(tmp_path / "s")) <= 2 * 4096 + 512  # plus the one stop note
    small = tx.TranscriptWriter(tmp_path / "b", max_backlog_bytes=100)
    small.request(method="POST", path="v1/messages", transport="http", token="work", headers=[], body=b"y" * 1000)
    small.close()
    request = next(r for r in tx.iter_records(tmp_path / "b") if r["type"] == "request")
    assert request["dropped"] == "backlog" and "body" not in request and request["bytes"] == 1000
    assert small.dropped["backlog"] == 1


def test_transcript_reader_follows_the_live_segment(tmp_path):
    tx = transcript_mod()
    where = tmp_path / "t"
    writer = tx.TranscriptWriter(where, segment_bytes=2048, max_total_bytes=1 << 20)
    got, done = [], threading.Event()

    def follow():
        for record in tx.iter_records(where, follow=True, poll=0.01, stop=done.is_set):
            got.append(record)

    reader = threading.Thread(target=follow, daemon=True)
    reader.start()
    for batch in range(5):  # records arrive while the reader waits; segments rotate and compress under it
        for _ in range(10):
            writer.request(method="POST", path="v1/messages", transport="http", token="work", headers=[], body=b"z" * 200)
        time.sleep(0.1)
    writer.close()
    total = 1 + 50 + 1
    deadline = time.monotonic() + 20
    while len([r for r in got if r["n"] is not None]) < total and time.monotonic() < deadline:
        time.sleep(0.05)
    done.set()
    reader.join(10)
    assert [r["n"] for r in got if r["n"] is not None] == list(range(1, total + 1))
    assert len(tx.segments(where)) > 2
    # the pilot monitor's own reader (setup/monitor) reads the same records
    try:
        wire = importlib.import_module("monitor.wire")
    except Exception:  # noqa: BLE001  (the monitor package is not present)
        return
    reading = wire.SegmentReader(where)
    assert [(r["session"], r["n"]) for r in reading.read()] == [(r["session"], r["n"]) for r in got]
    reading.close()


def test_transcript_config_rules(tmp_path, fakes):
    path = make_config(tmp_path, fakes)
    raw = json.loads(path.read_text())
    state_dir = Path(raw["state_dir"])
    for transcript in ({"enabled": True}, {"enabled": True, "dir": str(state_dir / "receipts" / "t")},
                       {"enabled": True, "dir": str(state_dir / "teacher")}, {"enabled": True, "dir": str(state_dir / "cache" / "x")},
                       {"enabled": True, "dir": str(tmp_path / "t"), "when_full": "wrap"},
                       {"enabled": True, "dir": str(tmp_path / "t"), "segment_mb": 0},
                       {"enabled": True, "dir": str(tmp_path / "t"), "segment_mb": 2048, "max_total_gb": 1},
                       {"enabled": True, "dir": str(tmp_path / "t"), "max_backlog_mb": "lots"}):
        bad = dict(raw, agent=dict(raw["agent"], transcript=transcript))
        p = tmp_path / "bad.json"
        p.write_text(json.dumps(bad))
        with pytest.raises(config_mod.ConfigError):
            config_mod.Config(p)
    good = dict(raw, agent=dict(raw["agent"], transcript={"enabled": True, "dir": "transcript", "segment_mb": 1}))
    p = tmp_path / "good.json"
    p.write_text(json.dumps(good))
    cfg = config_mod.Config(p)
    assert cfg.transcript_dir == tmp_path / "transcript" and cfg.transcript_segment == 1024 * 1024
    assert cfg.transcript_compress and cfg.transcript_when_full == "drop_oldest"


# Live check -------------------------------------------------------------------

@pytest.mark.skipif(os.environ.get("D153_EGRESS_LIVE_HF") != "1", reason="set D153_EGRESS_LIVE_HF=1 for the live Hub check")
def test_live_hub_through_the_gateway(tmp_path):
    policy = json.loads(POLICY.read_text())
    entry = next(d for d in policy["datasets"] if d.get("repo") == "nvidia/Nemotron-SWE-v1")
    fakes = {"provider": type("P", (), {"server": type("S", (), {"url": "http://127.0.0.1:9"})()})(),
             "hub": type("H", (), {"server": type("S", (), {"url": "https://huggingface.co"})()})(),
             "kimi": type("P", (), {"server": type("S", (), {"url": "http://127.0.0.1:9"})()})(),
             "aggregator": type("P", (), {"server": type("S", (), {"url": "http://127.0.0.1:9"})()})(),
             "pypi": type("P", (), {"server": type("S", (), {"url": "http://127.0.0.1:9"})()})()}
    path = make_config(tmp_path / "live", fakes, gate=False)
    raw = json.loads(path.read_text())
    raw["hf"]["redirect_hosts"] = ["huggingface.co", "*.huggingface.co", "hf.co", "*.hf.co"]
    path.write_text(json.dumps(raw))
    gw = GatewayThread(path)
    try:
        c = client(gw, tmp_path)
        local, receipt = egress.fetch(c, entry["repo"], "README.md", entry["revisions"][0], tmp_path / "README.md", wait=120)
        assert receipt["license"] in entry["licenses"] and receipt["row_index"] is None
        status, headers, _ = http(gw.url + f"/hf/datasets/{entry['repo']}/resolve/{entry['revisions'][0]}/data/r2e_gym.jsonl",
                                  "HEAD", headers=auth())
        assert status == 200 and len(headers["etag"].strip('"')) == 64 and int(headers["x-linked-size"]) > 0
        print(json.dumps({"readme_sha256": receipt["sha256"], "size": receipt["size"], "data_etag": headers["etag"],
                          "data_size": headers["x-linked-size"]}))
    finally:
        gw.stop()


@pytest.mark.skipif(not os.environ.get("D153_EGRESS_LIVE_TEACHERS"),
                    reason="set D153_EGRESS_LIVE_TEACHERS to an operator gateway config with the three teacher routes")
def test_live_teacher_routes(tmp_path):
    """One tiny call per API teacher route against the real upstreams (operator machine only).

    D153_EGRESS_LIVE_TEACHERS names an operator gateway configuration whose
    [teachers.*] tables configure kimi-k3, glm-5.3 and glm-5.3-flash (key
    files, upstreams, model ids, pins and budgets). Only those tables are read;
    the gateway runs on loopback with a local copy of the data policy that
    enables the three routes with a small budget (the committed policy
    enables all three with their full budgets). The receipts are checked
    with the Judge's code and a pinned route's answer must name its provider.
    """
    source = Path(os.environ["D153_EGRESS_LIVE_TEACHERS"]).resolve()
    tables = config_mod._load(source).get("teachers") or {}
    assert sorted(tables) == sorted(API_ROUTES)
    loaded = {name: config_mod.TeacherConfig(name, entry, source.parent) for name, entry in tables.items()}
    secrets = [t.key for t in loaded.values()]
    data = policy_data(budget=200_000)
    absent = type("A", (), {"server": type("S", (), {"url": "http://127.0.0.1:9"})()})()  # nothing listens there
    path = make_config(tmp_path / "live", {"provider": absent, "hub": absent, "kimi": absent, "aggregator": absent, "pypi": absent},
                       policy=data, gate=False)
    raw = json.loads(path.read_text())
    raw["hf"]["enabled"] = raw["pypi"]["enabled"] = raw["arxiv"]["enabled"] = raw["agent"]["enabled"] = False
    path.write_text(json.dumps(raw))
    gw = GatewayThread(path, prepare=lambda cfg: setattr(cfg, "teachers", loaded))  # the keys stay in memory only
    results = {}
    try:
        c = client(gw, tmp_path)
        listing = egress.teachers(c)["teachers"]
        assert [t["teacher"] for t in listing] == list(API_ROUTES) and all(t["serving"] for t in listing), listing
        judge = judge_policy(data)
        for name in API_ROUTES:
            request = {"model": name, "max_tokens": 1024,
                       "messages": [{"role": "user", "content": "Reply with the single word ok."}]}
            started = time.time()
            response, receipt = egress.teacher_call(c, name, request)
            integrity.verify_receipt(receipt, public_key(), judge, time.time(), "teacher")
            spec = judge.teacher_route(name, "api")
            assert spec["status"] == "enabled" and receipt["teacher"] == name and receipt["model"] in spec["models"]
            body = (tmp_path / "ws/research/teacher" / (receipt["id"] + ".json")).read_bytes()
            assert hashlib.sha256(body).hexdigest() == receipt["response_sha256"]
            tcfg = loaded[name]
            if tcfg.provider_pin:  # an aggregator route: pinned with fallbacks off, and the answer names the provider
                assert isinstance(response.get("provider"), str) and response["provider"] == receipt["provider"]
                accepted = {re.sub(r"[^a-z0-9]", "", n.lower()) for n in tcfg.response_providers}
                assert re.sub(r"[^a-z0-9]", "", receipt["provider"].lower()) in accepted
            texts = integrity.response_texts(response)
            results[name] = {"receipt": receipt["id"], "upstream_model": receipt["upstream_model"],
                             "response_model": receipt["response_model"], "provider": receipt["provider"],
                             "provider_pin": receipt["provider_pin"], "usage": receipt["usage"],
                             "finish_reason": (response.get("choices") or [{}])[0].get("finish_reason"),
                             "text_chars": sum(len(t) for t in texts), "seconds": round(time.time() - started, 2),
                             "budget": budget_of(gw, name)}
            assert results[name]["budget"]["spent_tokens"] > 0
    finally:
        gw.stop()
    logs = "".join(p.read_text() for p in (tmp_path / "live" / "state" / "logs").glob("*.jsonl"))
    leaked = any(secret in logs for secret in secrets)  # never named in an assertion message
    assert leaked is False
    print(json.dumps(results, indent=1, sort_keys=True))


# Decision 33 (2026-10-09): roles split at fetch time, SWE-smith freed from the
# SWE-bench/* glob only.


def _row_index(tmp_path, policy, rows, **rule_fields):
    from egress_gateway import hf as hf_mod
    from egress_gateway.policy import FileRule
    path = tmp_path / "rows.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    entry = policy.dataset_entry("someone/tasks", "a" * 40)
    rule = FileRule("someone/tasks", "a" * 40, "rows.jsonl", entry, "mit", [], ["mit"])
    rule.row_fields = policy.file_fields(rule)
    for key, value in rule_fields.items():
        setattr(rule, key, value)
    return hf_mod.build_row_index(path, "rows.jsonl", rule, policy)


def test_row_index_admits_denied_task_rows_only_in_task_files(tmp_path):
    policy = DataPolicy(POLICY)
    task = {"instance_id": "a", "problem_statement": "Totals are off by one.", "model": "gpt-4o"}
    answer = {"role": "assistant", "content": "a"}
    # a task file: the gpt-4o task row is admitted and named apart, a held one is not
    _, stats, names = _row_index(tmp_path, policy, [
        task, {"instance_id": "b", "problem_statement": "Another task."},
        dict(task, instance_id="c", model="Qwen3.8-27B"), dict(task, instance_id="d", model="kimi-k3")])
    assert stats["admitted"] == 3 and stats["dropped"] == {"generator_held": 1}
    assert stats["task_rows"] == 1 and stats["task_generators"] == ["gpt-4o"] and names == ["kimi-k3"]
    # a file with response rows keeps the screen of before: the gpt-4o task row is dropped
    _, stats, names = _row_index(tmp_path, policy, [
        task, {"id": 1, "model": "kimi-k3", "messages": [{"role": "user", "content": "u"}, answer]},
        {"id": 2, "model": "gpt-4o", "messages": [{"role": "user", "content": "u"}, answer]},
        {"id": 3, "model": "gpt-4o", "problem_statement": "p", "output": "the fix"}])
    assert stats["admitted"] == 1 and stats["dropped"] == {"generator_denied": 3}
    assert stats["task_rows"] == 0 and stats["task_generators"] == [] and names == ["kimi-k3"]
    # a card that counts a denied mention: task rows need no row field in a task file
    bare = {"instance_id": "e", "problem_statement": "A task."}
    _, stats, _ = _row_index(tmp_path, policy, [bare, {"id": 4, "messages": [{"role": "user", "content": "u"}, answer]}],
                             require_row_generator=True, card_mentions=["GPT-4o"])
    assert stats["admitted"] == 1 and stats["dropped"] == {"generator_undeclared": 1}
    assert stats["task_rows"] == 1 and stats["task_generators"] == ["GPT-4o"]
    _, stats, names = _row_index(tmp_path, policy, [bare, {"id": 5, "generator": "kimi-k3", "messages": [answer]}],
                                 require_row_generator=True, card_mentions=["GPT-4o"])
    assert stats["admitted"] == 1 and stats["dropped"] == {"generator_undeclared": 1} and stats["task_generators"] == []
    # a card that counts a held mention keeps task rows out too
    _, stats, _ = _row_index(tmp_path, policy, [bare], require_row_generator=True, card_mentions=["Qwen3.8"],
                             card_held=True)
    assert stats["admitted"] == 0 and stats["dropped"] == {"generator_undeclared": 1}


def test_gateway_deny_list_frees_swe_smith_only():
    policy = DataPolicy(POLICY)
    assert not policy.denied_repo("SWE-bench/SWE-smith") and not policy.denied_repo("SWE-bench/SWE-smith-py")
    for repo in ("SWE-bench/SWE-bench_Verified", "SWE-bench/SWE-smith-trajectories", "SWE-bench/SWE-bench",
                 "princeton-nlp/SWE-bench_Verified", "someone/swe-bench-verified-mini"):
        assert policy.denied_repo(repo), repo
    assert policy.generator_verdict(["claude-3-7-sonnet"]) == "denied"
    assert policy.generator_verdict(["claude-3-7-sonnet"], "task") is None
    assert policy.generator_verdict(["Qwen3.8"], "task") == "held"


# Review of decision 33: the task row screen is fail closed at fetch time, and
# the gateway refuses a policy whose roles or exceptions the Judge refuses.


def test_row_index_keeps_hidden_responses_of_a_denied_family_out(tmp_path):
    policy = DataPolicy(POLICY)
    turns = [{"role": "user", "content": "u"}, {"role": "assistant", "content": "the fix"}]
    rows = [{"instance_id": "a", "problem_statement": "p", "model": "gpt-4o", "messages": json.dumps(turns)},
            {"instance_id": "b", "problem_statement": "p", "model": "claude-3-7-sonnet", "steps": turns},
            {"instance_id": "c", "problem_statement": "p", "model": "gpt-4o", "model_patch": "diff --git a/x b/x"},
            {"instance_id": "d", "prompt": "Human: fix\n\nAssistant: done", "model": "gpt-4o"}]
    _, stats, names = _row_index(tmp_path, policy, rows)
    assert stats["admitted"] == 0 and stats["dropped"] == {"generator_denied": 4}
    assert stats["task_rows"] == 0 and stats["task_generators"] == [] and names == []
    # under a card that counts a denied mention, such rows without a row field stay out as well
    bare = [{k: v for k, v in row.items() if k != "model"} for row in rows]
    _, stats, _ = _row_index(tmp_path, policy, bare, require_row_generator=True, card_mentions=["GPT-4o"])
    assert stats["admitted"] == 0 and stats["dropped"] == {"generator_undeclared": 4} and stats["task_rows"] == 0


@pytest.mark.parametrize("change", [
    lambda d: d["generators"].update(denied_roles=["task"]),
    lambda d: d["generators"].update(held_roles=[]),
    lambda d: d["deny"]["exceptions"].append({"repo": "SWE-bench/SWE-bench_Verified", "overrides": ["*swebench?verified*"]}),
    lambda d: d["deny"]["exceptions"].append({"repo": "princeton-nlp/SWE-bench_Verified", "overrides": ["SWE-bench/*"]}),
])
def test_gateway_refuses_policy_roles_and_exceptions_the_judge_refuses(tmp_path, change):
    from egress_gateway.policy import PolicyError
    data = json.loads(Path(POLICY).read_text())
    change(data)
    path = tmp_path / "data-policy.json"
    path.write_text(json.dumps(data))
    with pytest.raises(PolicyError, match="refuses to start"):
        DataPolicy(path)
