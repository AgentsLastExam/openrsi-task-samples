#!/usr/bin/env python3
"""Scripted OpenAI compatible stub of the vLLM 0.26.0 chat server (M1 rig).

Standard library only, Python 3.8 or newer, so the same file runs in the
Slurm job, on a laptop and inside an E2B sandbox (``python3.11 -I -S``).

What it reproduces, and where each rule comes from (vLLM 0.26.0 source):

* Response body: ``ChatCompletionResponse.model_dump()`` rendered by
  Starlette ``JSONResponse`` (``json.dumps(..., ensure_ascii=False,
  allow_nan=False, indent=None, separators=(",", ":"))``), with the field
  order of ``entrypoints/openai/chat_completion/protocol.py:55-137`` and
  ``entrypoints/openai/engine/protocol.py:105-120,353-365``; an empty
  ``tool_calls`` list is dropped (``ChatMessage._serialize``).
* Output parsing: ``--reasoning-parser nemotron_v3`` plus
  ``--tool-call-parser qwen3_coder`` share one engine
  (``parser/nemotron_v3.py``, ``parser/qwen3.py``,
  ``parser/engine/parser_engine.py:645-700,340-423``): text before
  ``</think>`` is reasoning (trailing whitespace stripped), ``<tool_call>``
  blocks become tool calls whose arguments are ``json.dumps(params,
  ensure_ascii=False)`` of the ``<parameter=...>`` values with one
  wrapping newline trimmed and then coerced to the request's tool schema
  (``tool_parsers/utils.py:620-790``); content is stripped when a tool was
  called and becomes ``null`` when empty.
* Tool call ids ``chatcmpl-tool-<16 hex>`` (``entrypoints/chat_utils.py``
  ``make_tool_call_id``), response ids ``chatcmpl-<X-Request-Id or 16 hex>``
  (``entrypoints/openai/chat_completion/serving.py:278``).
* ``finish_reason`` ``tool_calls`` when tools were called with tool choice
  auto (``serving.py:939-1000``), else ``stop``.
* The context overflow error: HTTP 400 with ``ErrorResponse`` body
  ``{"error":{"message":...,"type":"BadRequestError","param":"input_tokens",
  "code":400}}``, message text of ``renderers/params.py:434-452`` plus the
  ``VLLMValidationError.__str__`` suffix (``exceptions.py:29-36``).

What it does not reproduce: real token counts (``usage`` values are
estimates from byte lengths and are labelled as such in the recording),
timing, sampling, streaming. Timings measured against this stub are never
model timings.

Every request is appended to a JSONL recording: method, path, request
line version, headers in arrival order, raw body bytes (base64) and their
sha256, and the full response the stub sent.
"""

from __future__ import annotations

import argparse
import base64
import email.utils
import hashlib
import http.server
import json
import math
import os
import random
import re
import socketserver
import sys
import threading
import time

VLLM_VERSION = "0.26.0"
DEFAULT_MAX_MODEL_LEN = 262144
THINK_START = "<think>"
THINK_END = "</think>"
TOOL_START = "<tool_call>"
TOOL_END = "</tool_call>"
FUNC_PREFIX = "<function="
FUNC_END = "</function>"

_PARAM_RE = re.compile(
    r"<\s*parameter\s*=\s*([^>]*)>"
    r"(.*?)"
    r"(?:<\s*/\s*parameter\s*>|(?=<\s*parameter\s*=))",
    re.DOTALL,
)
_FUNC_RE = re.compile(r"<function=([^>]*)>(.*?)(?:</function>|$)", re.DOTALL)

# tool_parsers/utils.py _TYPE_ALIASES (vLLM 0.26.0)
_TYPE_ALIASES = {
    "str": "string", "text": "string", "varchar": "string", "char": "string",
    "enum": "string", "int": "integer", "int32": "integer", "int64": "integer",
    "uint": "integer", "uint32": "integer", "uint64": "integer",
    "long": "integer", "short": "integer", "unsigned": "integer",
    "float": "number", "float32": "number", "float64": "number",
    "double": "number", "bool": "boolean", "dict": "object", "arr": "array",
    "list": "array", "sequence": "array",
}


# Parsing replica.
def _trim_wrapping_newlines(value):
    if value.startswith("\n"):
        value = value[1:]
    if value.endswith("\n"):
        value = value[:-1]
    return value


def _is_json_finite(value):
    if isinstance(value, float):
        return math.isfinite(value)
    if isinstance(value, list):
        return all(_is_json_finite(item) for item in value)
    if isinstance(value, dict):
        return all(_is_json_finite(item) for item in value.values())
    return True


def extract_types_from_schema(schema):
    if schema is None or not isinstance(schema, dict):
        return ["string"]
    types = set()
    if "type" in schema:
        value = schema["type"]
        if isinstance(value, str):
            types.add(value)
        elif isinstance(value, list):
            types.update(t for t in value if isinstance(t, str))
    if isinstance(schema.get("enum"), list) and schema["enum"]:
        for value in schema["enum"]:
            if value is None:
                types.add("null")
            elif isinstance(value, bool):
                types.add("boolean")
            elif isinstance(value, int):
                types.add("integer")
            elif isinstance(value, float):
                types.add("number")
            elif isinstance(value, str):
                types.add("string")
            elif isinstance(value, list):
                types.add("array")
            elif isinstance(value, dict):
                types.add("object")
    for field in ("anyOf", "oneOf", "allOf"):
        if isinstance(schema.get(field), list):
            for choice in schema[field]:
                types.update(extract_types_from_schema(choice))
    return list(types) if types else ["string"]


def coerce_to_schema_type(value, schema_type):
    if isinstance(schema_type, str):
        schema_type = [schema_type]
    normalized = set()
    for item in schema_type:
        key = item.strip().lower()
        normalized.add(_TYPE_ALIASES.get(key, key))
    for candidate in ("null", "integer", "number", "boolean", "object", "array", "string"):
        if candidate not in normalized:
            continue
        if candidate == "null":
            if value.lower() == "null":
                return None
            continue
        if candidate == "string":
            return value
        if candidate == "integer":
            try:
                return int(value)
            except (ValueError, TypeError):
                continue
        if candidate == "number":
            try:
                number = float(value)
            except (ValueError, TypeError):
                continue
            if not math.isfinite(number):
                continue
            return number if number != int(number) else int(number)
        if candidate == "boolean":
            lowered = value.lower().strip()
            if lowered in ("true", "1"):
                return True
            if lowered in ("false", "0"):
                return False
            continue
        if candidate in ("object", "array"):
            try:
                parsed = json.loads(value)
            except (ValueError, TypeError):
                continue
            if _is_json_finite(parsed):
                return parsed
            continue
    try:
        parsed = json.loads(value)
    except ValueError:
        return value
    if not _is_json_finite(parsed):
        return value
    return parsed


def _coerce_value(value, schema):
    if isinstance(value, str):
        coerced = coerce_to_schema_type(value, extract_types_from_schema(schema))
        if coerced is not value:
            return coerced, True
        return value, False
    if isinstance(value, dict):
        props = schema.get("properties")
        if isinstance(props, dict):
            return value, _coerce_dict(value, props)
        return value, False
    if isinstance(value, list):
        items = schema.get("items")
        changed = False
        if isinstance(items, dict):
            for index, item in enumerate(value):
                coerced, item_changed = _coerce_value(item, items)
                if item_changed:
                    value[index] = coerced
                    changed = True
        return value, changed
    as_str = json.dumps(value, ensure_ascii=False)
    coerced = coerce_to_schema_type(as_str, extract_types_from_schema(schema))
    if type(coerced) is not type(value) or coerced != value:
        return coerced, True
    return value, False


def _coerce_dict(args, properties):
    changed = False
    for key, value in list(args.items()):
        prop = properties.get(key)
        if not isinstance(prop, dict):
            continue
        coerced, value_changed = _coerce_value(value, prop)
        if value_changed:
            args[key] = coerced
            changed = True
    return changed


def tool_properties(tools, name):
    for tool in tools or ():
        if not isinstance(tool, dict) or tool.get("type", "function") != "function":
            continue
        function = tool.get("function") or {}
        if function.get("name") == name:
            return (function.get("parameters") or {}).get("properties", {}) or {}
    return {}


def _arguments(raw_args, name, tools):
    params = {}
    for match in _PARAM_RE.finditer(raw_args):
        params[match.group(1)] = _trim_wrapping_newlines(match.group(2))
    text = json.dumps(params, ensure_ascii=False)
    properties = tool_properties(tools, name) if tools and name else {}
    if properties:
        args = json.loads(text)
        if isinstance(args, dict) and _coerce_dict(args, properties):
            return json.dumps(args, ensure_ascii=False)
    return text


def parse_output(text, tools=None, thinking=True):
    """(reasoning, content, [(name, arguments_json)]) as vLLM 0.26.0 parses
    a non streaming nemotron_v3 plus qwen3_coder generation."""
    reasoning = None
    rest = text
    if thinking:
        end = text.find(THINK_END)
        tool_at = text.find(TOOL_START)
        if end >= 0 and (tool_at < 0 or end < tool_at):
            reasoning, rest = text[:end], text[end + len(THINK_END):]
        elif tool_at >= 0:
            reasoning, rest = text[:tool_at], text[tool_at:]
        else:
            reasoning, rest = text, ""
        reasoning = reasoning.replace(THINK_START, "")
        reasoning = reasoning.rstrip() or None
    rest = rest.replace(THINK_END, "")
    calls = []
    parts = []
    position = 0
    while True:
        start = rest.find(TOOL_START, position)
        if start < 0:
            parts.append(rest[position:])
            break
        parts.append(rest[position:start])
        stop = rest.find(TOOL_END, start)
        block = rest[start + len(TOOL_START): stop if stop >= 0 else len(rest)]
        for match in _FUNC_RE.finditer(block):
            name = match.group(1)
            calls.append((name, _arguments(match.group(2), name, tools)))
        position = len(rest) if stop < 0 else stop + len(TOOL_END)
    content = "".join(parts)
    if calls:
        content = content.strip()
    return reasoning, (content or None), calls


def render_output(reasoning=None, content="", tool_calls=()):
    """The generation text a Nemotron 3.5 model would emit for these parts
    (the chat template already opened ``<think>``)."""
    text = ""
    if reasoning is not None:
        text += reasoning + "\n" + THINK_END + "\n\n"
    text += content or ""
    blocks = []
    for name, params in tool_calls:
        body = "".join(
            "<parameter=%s>\n%s\n</parameter>\n" % (key, value)
            for key, value in params.items()
        )
        blocks.append(TOOL_START + "\n" + FUNC_PREFIX + name + ">\n" + body + FUNC_END + "\n" + TOOL_END)
    if blocks:
        if text and not text.endswith("\n"):
            text += "\n"
        text += "\n".join(blocks)
    return text


# VLLM 0.26.0 response bodies.
def render_json(value):
    """Starlette JSONResponse.render."""
    return json.dumps(
        value, ensure_ascii=False, allow_nan=False, indent=None, separators=(",", ":")
    ).encode("utf-8")


class Ids:
    def __init__(self, seed=None):
        self._rng = random.Random(seed)
        self._lock = threading.Lock()

    def uuid16(self):
        with self._lock:
            return "%016x" % (self._rng.getrandbits(64))


def estimate_tokens(data):
    """A stub estimate (4 bytes per token), never a model count."""
    return max(1, (len(data) + 3) // 4)


def chat_completion(request, text, *, ids, model, request_id, prompt_tokens,
                    created=None, stop_reason=None):
    tools = request.get("tools") or None
    thinking = ((request.get("chat_template_kwargs") or {}).get("enable_thinking", True)) is not False
    reasoning, content, calls = parse_output(text, tools, thinking)
    if request.get("include_reasoning", True) is False:
        reasoning = None
    tool_choice = request.get("tool_choice")
    if tool_choice is None and tools:
        tool_choice = "auto"
    message = {
        "role": "assistant",
        "content": content,
        "refusal": None,
        "annotations": None,
        "audio": None,
        "function_call": None,
    }
    auto_called = False
    if tools and tool_choice == "auto" and calls:
        auto_called = True
        message["tool_calls"] = [
            {
                "id": "chatcmpl-tool-" + ids.uuid16(),
                "type": "function",
                "function": {"name": name, "arguments": arguments},
            }
            for name, arguments in calls
        ]
    message["reasoning"] = reasoning
    completion_tokens = estimate_tokens(text.encode("utf-8"))
    return {
        "id": "chatcmpl-" + request_id,
        "object": "chat.completion",
        "created": int(time.time()) if created is None else created,
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": message,
                "logprobs": None,
                "finish_reason": "tool_calls" if auto_called else "stop",
                "stop_reason": stop_reason,
                "token_ids": None,
                "routed_experts": None,
            }
        ],
        "service_tier": None,
        "system_fingerprint": None,
        "usage": {
            "prompt_tokens": prompt_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
            "completion_tokens": completion_tokens,
            "prompt_tokens_details": None,
        },
        "prompt_logprobs": None,
        "prompt_token_ids": None,
        "prompt_text": None,
        "kv_transfer_params": None,
        "ec_transfer_params": None,
        "metrics": None,
    }


def context_length_error(request, max_model_len=DEFAULT_MAX_MODEL_LEN):
    """The 400 body vLLM 0.26.0 returns when the prompt exceeds the context
    (``renderers/params.py:_token_len_check``; the tokenizer truncates at
    ``max_input_tokens + 1``, hence the "at least" form)."""
    if request.get("max_completion_tokens") is not None:
        output_tokens = int(request["max_completion_tokens"])
    else:
        output_tokens = int(request.get("max_tokens") or 0)
    max_input = max_model_len - output_tokens
    count = max_input + 1
    qualifier = "at least "
    total = count + output_tokens
    message = (
        "This model's maximum context length is %d tokens. However, you requested "
        "%d output tokens and your prompt contains %s%d input tokens, for a total of "
        "%s%d tokens. Please reduce the length of the input prompt or the number of "
        "requested output tokens. (parameter=input_tokens, value=%d)"
        % (max_model_len, output_tokens, qualifier, count, qualifier, total, count)
    )
    return 400, {"error": {"message": message, "type": "BadRequestError", "param": "input_tokens", "code": 400}}


def internal_error(message="Internal server error"):
    return 500, {"error": {"message": message, "type": "InternalServerError", "param": None, "code": 500}}


# Scripts.
BASH_NAMES = ("terminal", "execute_bash", "bash")
EDITOR_NAMES = ("file_editor", "str_replace_editor")
FINISH_NAMES = ("finish",)


def _tool_names(request):
    return [
        (tool.get("function") or {}).get("name")
        for tool in request.get("tools") or ()
        if isinstance(tool, dict)
    ]


def resolve_tool(request, role):
    names = _tool_names(request)
    if role in names:
        return role
    wanted = {"bash": BASH_NAMES, "editor": EDITOR_NAMES, "finish": FINISH_NAMES}.get(role, (role,))
    for name in wanted:
        if name in names:
            return name
    raise LookupError("no tool for role %r in %r" % (role, names))


def fill_required(request, name, args):
    """Add required parameters the script left out (first enum value, else a
    neutral value of the declared type) so the call validates."""
    for tool in request.get("tools") or ():
        function = (tool or {}).get("function") or {}
        if function.get("name") != name:
            continue
        params = function.get("parameters") or {}
        props = params.get("properties") or {}
        for key in params.get("required") or ():
            if key in args:
                continue
            schema = props.get(key) or {}
            if schema.get("enum"):
                args[key] = str(schema["enum"][0])
            else:
                types = extract_types_from_schema(schema)
                args[key] = "false" if "boolean" in types else ("0" if ("integer" in types or "number" in types) else "")
    return args


def last_user_text(request):
    for message in reversed(request.get("messages") or ()):
        if message.get("role") != "user":
            continue
        content = message.get("content")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            return "".join(
                part.get("text", "") for part in content if isinstance(part, dict)
            )
        return ""
    return ""


class Script:
    """A scripted model. ``steps`` is a list of actions taken in call order:

    * ``{"text": "..."}``: a raw generation, parsed as vLLM would.
    * ``{"reasoning": "...", "content": "...", "tools": [{"role" or "name":
      ..., "args": {...}}]}``: rendered to generation text, then parsed.
    * ``{"error": "context_length"}`` or ``{"error": "internal"}``.

    ``terminus`` mode answers the three summarization subagent prompts of
    Terminus 2 (Harbor 0.3.0 ``terminus_2.py:801-933``: summary, questions,
    answers) by their opening words and takes ``steps`` only for the main
    loop.
    """

    SUMMARY_PROMPT = "You are about to hand off your work to another AI agent."
    QUESTIONS_PROMPT = "You are picking up work from a previous AI agent on this task:"
    ANSWERS_PROMPT = "The next agent has a few questions for you, please answer each of them one by one in detail:"
    QUESTIONS_MARK = "STUB-QUESTIONS"

    def __init__(self, data):
        self.mode = data.get("mode", "sequence")
        self.steps = list(data.get("steps") or ())
        self.after = data.get("after") or {"content": "", "reasoning": "Done.", "tools": [{"role": "finish", "args": {"message": "Done."}}]}
        self.index = 0
        self.calls = 0
        self.lock = threading.Lock()
        self.log = []

    def next_action(self, request):
        with self.lock:
            self.calls += 1
            if self.mode == "terminus":
                text = last_user_text(request)
                if text.startswith(self.SUMMARY_PROMPT):
                    self.log.append("summary")
                    return {"reasoning": "Summarizing for the handoff.", "content": "STUB-SUMMARY: listed /app, inspected files, wrote a draft regex to /tmp/draft.txt."}
                if text.startswith(self.QUESTIONS_PROMPT):
                    self.log.append("questions")
                    return {"reasoning": "Asking questions.", "content": self.QUESTIONS_MARK + ": 1. Which files exist? 2. Is /app/regex.txt present? 3. What did the draft contain? 4. Which shell is used? 5. Any errors seen?"}
                if text.startswith(self.ANSWERS_PROMPT):
                    self.log.append("answers")
                    return {"reasoning": "Answering.", "content": "STUB-ANSWERS: 1. Only the task files. 2. Not yet. 3. A placeholder. 4. bash. 5. None."}
            if self.index < len(self.steps):
                action = self.steps[self.index]
                self.index += 1
                self.log.append("step-%d" % self.index)
                return action
            self.log.append("after")
            return self.after


def action_text(request, action):
    if "text" in action:
        return action["text"]
    calls = []
    for spec in action.get("tools") or ():
        name = spec.get("name") or resolve_tool(request, spec.get("role", "bash"))
        args = dict(spec.get("args") or {})
        calls.append((name, fill_required(request, name, args)))
    return render_output(action.get("reasoning"), action.get("content", ""), calls)


# HTTP server.
class Recorder:
    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        self.seq = 0

    def write(self, record):
        with self.lock:
            self.seq += 1
            record["seq"] = self.seq
            if self.path:
                with open(self.path, "a", encoding="utf-8") as stream:
                    stream.write(json.dumps(record, sort_keys=True) + "\n")
                    stream.flush()
            return self.seq


def read_body(handler):
    if handler.headers.get("Transfer-Encoding", "").lower() == "chunked":
        chunks = []
        while True:
            line = handler.rfile.readline()
            size = int(line.split(b";", 1)[0].strip() or b"0", 16)
            if size == 0:
                while handler.rfile.readline() not in (b"\r\n", b"\n", b""):
                    pass
                return b"".join(chunks)
            chunks.append(handler.rfile.read(size))
            handler.rfile.readline()
    length = int(handler.headers.get("Content-Length") or 0)
    return handler.rfile.read(length) if length else b""


class StubHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "uvicorn"

    def log_message(self, fmt, *args):  # quiet
        pass

    @staticmethod
    def _headers(body, content_type="application/json"):
        headers = [
            ("date", email.utils.formatdate(usegmt=True)),
            ("server", "uvicorn"),
            ("content-length", str(len(body))),
        ]
        if content_type:
            headers.append(("content-type", content_type))
        return headers

    def _emit(self, status, headers, body):
        self.send_response_only(status)
        for key, value in headers:
            self.send_header(key, value)
        self.end_headers()
        if body:
            self.wfile.write(body)
        self.wfile.flush()

    def _record(self, body, status, headers, payload, note=None):
        record = {
            "t": time.time(),
            "method": self.command,
            "path": self.path,
            "version": self.request_version,
            "headers": [[key, value] for key, value in self.headers.items()],
            "body_b64": base64.b64encode(body).decode("ascii"),
            "body_sha256": hashlib.sha256(body).hexdigest(),
            "response": {
                "status": status,
                "headers": [list(item) for item in headers],
                "body_b64": base64.b64encode(payload).decode("ascii"),
                "body_sha256": hashlib.sha256(payload).hexdigest(),
            },
        }
        if note:
            record["note"] = note
        self.server.recorder.write(record)

    def do_GET(self):
        body = read_body(self)
        if self.path == "/health":
            status, payload, ctype = 200, b"", None
        elif self.path == "/v1/models":
            status = 200
            ctype = "application/json"
            payload = render_json({
                "object": "list",
                "data": [{
                    "id": self.server.model, "object": "model", "created": int(time.time()),
                    "owned_by": "vllm", "root": self.server.model, "parent": None,
                    "max_model_len": self.server.max_model_len, "permission": [],
                }],
            })
        else:
            status, payload, ctype = 404, render_json({"detail": "Not Found"}), "application/json"
        # Recorded before the reply: a client that has its answer can rely
        # on the record being there.
        headers = self._headers(payload, ctype)
        self._record(body, status, headers, payload)
        self._emit(status, headers, payload)

    def do_POST(self):
        body = read_body(self)
        note = None
        if self.path.rstrip("/") != "/v1/chat/completions":
            status, value = 404, {"detail": "Not Found"}
        else:
            try:
                request = json.loads(body.decode("utf-8"))
            except ValueError:
                request = None
            if not isinstance(request, dict):
                status, value = 400, {"error": {"message": "invalid JSON body", "type": "BadRequestError", "param": None, "code": 400}}
            else:
                action = self.server.script.next_action(request)
                note = {"call": self.server.script.calls, "step": self.server.script.log[-1]}
                if action.get("error") == "context_length":
                    status, value = context_length_error(request, self.server.max_model_len)
                elif action.get("error") == "internal":
                    status, value = internal_error()
                else:
                    try:
                        text = action_text(request, action)
                    except LookupError as error:
                        status, value = internal_error("stub: %s" % error)
                    else:
                        note["text"] = text
                        request_id = self.headers.get("X-Request-Id") or self.server.ids.uuid16()
                        status = 200
                        value = chat_completion(
                            request, text, ids=self.server.ids, model=self.server.model,
                            request_id=request_id, prompt_tokens=estimate_tokens(body),
                            stop_reason=self.server.stop_reason,
                        )
        payload = render_json(value)
        headers = self._headers(payload)
        self._record(body, status, headers, payload, note)
        self._emit(status, headers, payload)


class StubServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def make_server(host="127.0.0.1", port=0, *, script=None, record=None,
                model="nvidia/NVIDIA-Nemotron-3.5-Lightning-30B-A3B-BF16",
                max_model_len=DEFAULT_MAX_MODEL_LEN, seed=0, stop_reason=None):
    server = StubServer((host, port), StubHandler)
    server.script = Script(script or {})
    server.recorder = Recorder(record)
    server.ids = Ids(seed)
    server.model = model
    server.max_model_len = max_model_len
    server.stop_reason = stop_reason
    return server


def serve_in_thread(**kwargs):
    server = make_server(**kwargs)
    thread = threading.Thread(target=server.serve_forever, name="stub-model", daemon=True)
    thread.start()
    return server, thread


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--port-file")
    parser.add_argument("--script", help="JSON script file")
    parser.add_argument("--record", help="JSONL recording file")
    parser.add_argument("--model", default="nvidia/NVIDIA-Nemotron-3.5-Lightning-30B-A3B-BF16")
    parser.add_argument("--max-model-len", type=int, default=DEFAULT_MAX_MODEL_LEN)
    parser.add_argument("--seed", type=int, default=0)
    args = parser.parse_args(argv)
    script = None
    if args.script:
        with open(args.script, encoding="utf-8") as stream:
            script = json.load(stream)
    server = make_server(
        args.host, args.port, script=script, record=args.record, model=args.model,
        max_model_len=args.max_model_len, seed=args.seed,
    )
    port = server.server_address[1]
    if args.port_file:
        tmp = args.port_file + ".tmp"
        with open(tmp, "w") as stream:
            stream.write(str(port))
        os.replace(tmp, args.port_file)
    sys.stdout.write("stub-model listening on %s:%d\n" % (args.host, port))
    sys.stdout.flush()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
