"""The Work agent's transcript as timeline events.

Three inputs carry it, all operator side:

* Claude Code's own session files (``<CLAUDE_CONFIG_DIR>/projects/<cwd
  slug>/<session>.jsonl``; the harness sets ``CLAUDE_CONFIG_DIR`` to
  ``/home/agent/.claude``, which is ``<run dir>/agent-home/.claude`` on the
  host): one JSON entry per content block with a ``timestamp``. Best source.
* the harness's Agent output (``agent_output.txt``): Claude Code's
  ``--output-format stream-json`` lines, the same messages without times.
* the egress gateway's operator transcript of the agent route: the exact
  Messages API request and response bodies (events from the responses, tool
  results from the next request).

Events (``source`` ``transcript``): ``prompt``, ``assistant_text``,
``thinking``, ``tool_call``, ``tool_result``, ``model_call`` (one per model
response, with usage), ``api_error``, ``user_text`` and ``session``. Texts
are clipped; tool calls keep the command (Bash) or the path or pattern;
tool results keep the exit code, the error flag and the tail of the output.
"""
from __future__ import annotations

import gzip
import hashlib
import json
import re
import zlib
from dataclasses import dataclass, field
from typing import Any

from .common import clip, one_line, parse_time

# Rate limit wording of the provider and of Claude Code's own notices (for
# example a subscription's session or weekly window).
RATE_LIMIT_RE = re.compile(r"\b429\b|\b529\b|rate[ _-]?limit|usage limit|too many requests|overloaded|"
                           r"(?:session|weekly|daily|monthly|spend|usage) limit|out of usage|"
                           r"(?:hit|reached) your [\w .-]{0,40}limit", re.I)
# Plain text lines of the Agent output (not stream-json) are matched by words
# only: a bare 429 in a table of numbers is not a rate limit.
PLAIN_RATE_LIMIT_RE = re.compile(r"rate[ _-]?limit|too many requests|overloaded_error|usage limit|"
                                 r"(?:session|weekly|daily|monthly|spend) limit|out of usage|"
                                 r"(?:hit|reached) your [\w .-]{0,40}limit|"
                                 r"(?:API Error|status|HTTP)[: ]+(?:429|529)\b", re.I)
EXIT_RE = re.compile(r"(?:^|\n)\s*(?:Exit code|exit code|Command failed with exit code)[: ]+(-?\d+)")
ERROR_LINE_RE = re.compile(r"error|exception|traceback|failed|denied|not found|refused|no such|cannot|fatal|killed",
                           re.I)
DIGITS_RE = re.compile(r"0x[0-9a-f]+|[0-9a-f]{8,}|\d+", re.I)
TEXT_LIMIT = 600
COMMAND_LIMIT = 1200
OUTPUT_LIMIT = 800


@dataclass
class TranscriptState:
    tools: dict = field(default_factory=dict)        # tool_use_id -> {"tool", "key", "command"}
    results: set = field(default_factory=set)        # tool_use_ids whose result was emitted
    calls: set = field(default_factory=set)          # tool_use_ids whose call was emitted
    messages: set = field(default_factory=set)       # model response ids with a model_call event
    prompted: bool = False
    texts: set = field(default_factory=set)          # response id and digest of emitted assistant texts
    thoughts: set = field(default_factory=set)       # thinking blocks emitted (message id and text digest)


def event(t: float | None, kind: str, summary: str, /, **data) -> dict:
    return {"t": t, "source": "transcript", "kind": kind, "summary": summary, "data": data}


def tool_summary(name: str, value: Any) -> dict:
    """The fields of a tool input worth keeping, by tool."""
    data = value if isinstance(value, dict) else {}
    if name in ("Bash", "bash", "shell", "exec_command", "local_shell"):
        command = data.get("command") or data.get("cmd")
        if isinstance(command, list):
            command = " ".join(str(c) for c in command)
        out = {"command": clip(command or "", COMMAND_LIMIT)}
        if data.get("description"):
            out["description"] = one_line(data["description"], 200)
        if data.get("run_in_background"):
            out["background"] = True
        if data.get("timeout"):
            out["timeout_ms"] = data.get("timeout")
        return out
    for key in ("file_path", "notebook_path", "path"):
        if isinstance(data.get(key), str) and name in ("Read", "Write", "Edit", "MultiEdit", "NotebookEdit", "LS"):
            return {"path": data[key]}
    if name in ("Grep", "Glob"):
        return {k: one_line(data.get(k), 300) for k in ("pattern", "path", "glob") if data.get(k)}
    if name in ("Task", "Agent"):
        return {k: one_line(data.get(k), 300) for k in ("description", "subagent_type") if data.get(k)}
    if name == "TodoWrite":
        todos = data.get("todos") or []
        return {"todos": len(todos), "in_progress": [one_line(t.get("content"), 120) for t in todos
                                                     if isinstance(t, dict) and t.get("status") == "in_progress"][:3]}
    if name in ("WebFetch", "WebSearch"):
        return {k: one_line(data.get(k), 300) for k in ("url", "query") if data.get(k)}
    return {"input": one_line(json.dumps(data, sort_keys=True, ensure_ascii=False, default=str), 400)}


def call_key(name: str, summary: dict, raw: Any = None) -> str:
    """Normalized identity of a tool call (repeated call detection): the
    whitespace normalized command of a shell call, else the tool name, what
    the summary shows and a digest of the whole input (two edits of one file
    with different text are different calls)."""
    if "command" in summary:
        return name + ":" + " ".join(str(summary["command"]).split())
    shown = summary.get("path") or summary.get("pattern") or summary.get("description") or ""
    whole = json.dumps(raw if raw is not None else summary, sort_keys=True, ensure_ascii=False, default=str)
    digest = hashlib.sha256(whole.encode("utf-8", errors="replace")).hexdigest()[:12]
    return f"{name}:{shown}#{digest}" if shown else f"{name}#{digest}"


def call_line(name: str, summary: dict) -> str:
    if "command" in summary:
        return f"{name}: {one_line(summary['command'], 160)}"
    if "path" in summary:
        return f"{name} {summary['path']}"
    if name in ("Grep", "Glob") and summary.get("pattern"):
        return f"{name} {summary['pattern']}"
    if name in ("Task", "Agent") and summary.get("description"):
        return f"{name}: {summary['description']}"
    if name == "TodoWrite":
        return f"TodoWrite {summary.get('todos')} items"
    return f"{name} {summary.get('input', '')}"[:200]


def content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict):
                if block.get("type") == "text":
                    parts.append(str(block.get("text", "")))
                elif block.get("type") == "image":
                    parts.append("[image]")
                elif "text" in block:
                    parts.append(str(block["text"]))
            elif isinstance(block, str):
                parts.append(block)
        return "\n".join(parts)
    return "" if content is None else str(content)


def exit_code_of(text: str) -> int | None:
    match = EXIT_RE.search(text[:400])
    return int(match.group(1)) if match else None


def error_signature(text: str) -> str:
    """A normalized line that names an error (numbers and hex replaced)."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    chosen = ""
    for line in reversed(lines):
        if ERROR_LINE_RE.search(line) and not line.lower().startswith("exit code"):
            chosen = line
            break
    if not chosen:
        chosen = next((line for line in lines if not line.lower().startswith("exit code")), lines[0] if lines else "")
    return DIGITS_RE.sub("#", chosen)[:200]


def message_events(message: dict, t: float | None, state: TranscriptState, *, api_error: bool = False,
                   extra: dict | None = None, tool_result_meta: dict | None = None,
                   error_meta: dict | None = None) -> list[dict]:
    """Events of one Messages API message (assistant response or user turn).

    ``error_meta`` carries what a Claude Code session entry says about an
    API error message (``apiErrorStatus``, ``error``, ``quotaLimits``).
    """
    extra = extra or {}
    out: list[dict] = []
    role = message.get("role")
    content = message.get("content")
    if role == "assistant":
        text_all = content_text(content)
        synthetic = message.get("model") == "<synthetic>"
        meta = {k: v for k, v in (error_meta or {}).items() if v not in (None, "", {}, [])}
        if api_error or (synthetic and (text_all.startswith("API Error") or meta)):
            status = meta.get("status")
            rate = (bool(RATE_LIMIT_RE.search(text_all)) or status in (429, 529)
                    or str(meta.get("error_type") or "") in ("rate_limit", "rate_limit_error", "overloaded_error"))
            out.append(event(t, "api_error", "API error: " + one_line(text_all, 200), message=clip(text_all, 600),
                             rate_limit=rate, **meta, **extra))
            return out
        if synthetic:
            if text_all.strip():
                out.append(event(t, "session", "notice: " + one_line(text_all, 160), subtype="synthetic",
                                 text=clip(text_all, 400), **extra))
            return out
        blocks = content if isinstance(content, list) else ([{"type": "text", "text": content}] if content else [])
        for block in blocks:
            if not isinstance(block, dict):
                continue
            kind = block.get("type")
            if kind == "text" and str(block.get("text", "")).strip():
                text = str(block["text"])
                # One text of one response, whichever input reports it first;
                # the same words in a later response are a new event.
                digest = f"{message.get('id') or ''}:" + hashlib.sha256(
                    text.encode("utf-8", errors="replace")).hexdigest()[:16]
                if digest in state.texts:
                    continue
                state.texts.add(digest)
                out.append(event(t, "assistant_text", "says: " + one_line(text, 200), text=clip(text, TEXT_LIMIT),
                                 chars=len(text), **extra))
            elif kind in ("thinking", "redacted_thinking"):
                text = str(block.get("thinking") or "")
                mark = f"{message.get('id')}:" + hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()[:16]
                if mark in state.thoughts:
                    continue
                state.thoughts.add(mark)
                out.append(event(t, "thinking", ("thinks: " + one_line(text, 120)) if text else "thinks (redacted)",
                                 text=clip(text, 300), chars=len(text), **extra))
            elif kind in ("tool_use", "server_tool_use"):
                tool_id = str(block.get("id") or "")
                if tool_id and tool_id in state.calls:
                    continue
                name = str(block.get("name") or "?")
                summary = tool_summary(name, block.get("input"))
                key = call_key(name, summary, block.get("input"))
                if tool_id:
                    state.calls.add(tool_id)
                    state.tools[tool_id] = {"tool": name, "key": key, "command": summary.get("command")}
                out.append(event(t, "tool_call", call_line(name, summary), tool=name, id=tool_id, key=key,
                                 server=kind == "server_tool_use", **summary, **extra))
        mid = message.get("id")
        usage = message.get("usage") if isinstance(message.get("usage"), dict) else None
        if mid and usage and mid not in state.messages:
            state.messages.add(mid)
            out_tokens = usage.get("output_tokens")
            out.append(event(t, "model_call", f"model call {message.get('model') or '?'} out {out_tokens} tok",
                             id=mid, model=message.get("model"), stop_reason=message.get("stop_reason"),
                             input_tokens=usage.get("input_tokens"), output_tokens=out_tokens,
                             cache_read=usage.get("cache_read_input_tokens"),
                             cache_creation=usage.get("cache_creation_input_tokens"), **extra))
        return out
    if role == "user":
        if isinstance(content, str):
            if not state.prompted:
                state.prompted = True
                out.append(event(t, "prompt", "prompt: " + one_line(content, 160), text=clip(content, TEXT_LIMIT),
                                 chars=len(content), **extra))
            elif content.strip():
                out.append(event(t, "user_text", "user: " + one_line(content, 160), text=clip(content, 400), **extra))
            return out
        for block in content or []:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_result":
                out.extend(tool_result_events(block, t, state, tool_result_meta, extra))
            elif block.get("type") == "text" and str(block.get("text", "")).strip():
                text = str(block["text"])
                if not state.prompted:
                    state.prompted = True
                    out.append(event(t, "prompt", "prompt: " + one_line(text, 160), text=clip(text, TEXT_LIMIT),
                                     chars=len(text), **extra))
                else:
                    out.append(event(t, "user_text", "user: " + one_line(text, 160), text=clip(text, 400), **extra))
    return out


def tool_result_events(block: dict, t: float | None, state: TranscriptState, meta: dict | None,
                       extra: dict) -> list[dict]:
    tool_id = str(block.get("tool_use_id") or "")
    if tool_id and tool_id in state.results:
        return []
    if tool_id:
        state.results.add(tool_id)
    known = state.tools.get(tool_id, {})
    name = known.get("tool", "?")
    text = content_text(block.get("content"))
    meta = meta if isinstance(meta, dict) else {}
    stdout, stderr = meta.get("stdout"), meta.get("stderr")
    if isinstance(stdout, str) or isinstance(stderr, str):
        combined = "\n".join(x for x in (stdout, stderr) if isinstance(x, str) and x)
        text = combined or text
    is_error = bool(block.get("is_error"))
    code = exit_code_of(content_text(block.get("content")))
    failed = is_error or (code is not None and code != 0)
    data = {"tool": name, "id": tool_id, "is_error": is_error, "exit_code": code, "chars": len(text),
            "output": clip(text, OUTPUT_LIMIT, tail=True), "key": known.get("key")}
    if meta.get("interrupted"):
        data["interrupted"] = True
    if failed:
        data["signature"] = error_signature(text)
    if known.get("command"):
        data["command"] = one_line(known["command"], 300)
    status = ("exit " + str(code)) if code is not None else ("error" if is_error else "ok")
    detail = (": " + one_line(data["signature"], 140)) if failed else ""
    return [event(t, "tool_result", f"{name} {status}{detail}", **data, **extra)]


# Claude Code session files and stream-json output.


def session_entry_events(entry: dict, state: TranscriptState, t_default: float | None = None) -> list[dict]:
    """Events of one line of a Claude Code session file or of stream-json output."""
    kind = entry.get("type")
    t = parse_time(entry.get("timestamp")) or t_default
    extra = {}
    if entry.get("isSidechain"):
        extra["sidechain"] = True
    session = entry.get("sessionId") or entry.get("session_id")
    if session:
        extra["session"] = str(session)[:36]
    if kind == "assistant" and isinstance(entry.get("message"), dict):
        quota = entry.get("quotaLimits") if isinstance(entry.get("quotaLimits"), dict) else {}
        error_meta = {"status": entry.get("apiErrorStatus"),
                      "error_type": entry.get("error") if isinstance(entry.get("error"), str) else None,
                      "quota": {k: quota.get(k) for k in ("status", "resetsAt", "rateLimitType", "overageStatus")
                                if quota.get(k) is not None}}
        return message_events(entry["message"], t, state, api_error=bool(entry.get("isApiErrorMessage")), extra=extra,
                              error_meta=error_meta)
    if kind == "user" and isinstance(entry.get("message"), dict):
        meta = entry.get("toolUseResult", entry.get("tool_use_result"))
        if entry.get("isMeta") or entry.get("isCompactSummary"):
            return []
        return message_events(entry["message"], t, state, extra=extra, tool_result_meta=meta)
    if kind == "system":
        subtype = str(entry.get("subtype") or "")
        if subtype == "init":
            return [event(t, "session", f"session start, model {entry.get('model')}", subtype="init",
                          model=entry.get("model"), tools=len(entry.get("tools") or []), **extra)]
        if subtype in ("turn_duration",):
            return []
        text = content_text(entry.get("content")) or json.dumps({k: v for k, v in entry.items()
                                                               if k not in ("type", "uuid", "parentUuid")},
                                                              default=str)[:600]
        if "error" in subtype or "retry" in subtype or "refusal" in subtype or entry.get("level") == "error":
            status = entry.get("error_status") or entry.get("status")
            return [event(t, "api_error", f"{subtype or 'system'}: " + one_line(text, 200), subtype=subtype,
                          message=clip(text, 600),
                          rate_limit=bool(RATE_LIMIT_RE.search(text)) or status in (429, 529),
                          refusal="refusal" in subtype, status=status, **extra)]
        return [event(t, "session", f"{subtype or 'system'}: " + one_line(text, 160), subtype=subtype,
                      text=clip(text, 400), **extra)]
    if kind == "result":
        text = str(entry.get("result") or "")
        data = {k: entry.get(k) for k in ("subtype", "is_error", "num_turns", "duration_ms", "total_cost_usd")}
        out = [event(t, "session", f"result {entry.get('subtype')} after {entry.get('num_turns')} turns",
                     text=clip(text, 400), **data, **extra)]
        if entry.get("is_error") and RATE_LIMIT_RE.search(text):
            out.append(event(t, "api_error", "result: " + one_line(text, 200), message=clip(text, 600),
                             rate_limit=True, **extra))
        return out
    if kind == "summary" and entry.get("summary"):
        return [event(t, "session", "summary: " + one_line(entry["summary"], 160), subtype="summary", **extra)]
    return []


def stream_line_events(line: str, state: TranscriptState, t_default: float | None) -> list[dict]:
    """One line of the harness Agent output: stream-json, or plain text (kept only if it names an error)."""
    text = line.strip()
    if text.startswith("[rsi-engine] agent_output: "):
        text = text[len("[rsi-engine] agent_output: "):]
    if text.startswith("{"):
        try:
            entry = json.loads(text)
        except ValueError:
            entry = None
        if isinstance(entry, dict):
            return session_entry_events(entry, state, t_default)
    if text and PLAIN_RATE_LIMIT_RE.search(text):
        return [event(t_default, "api_error", "agent output: " + one_line(text, 200), message=clip(text, 600),
                      rate_limit=True)]
    return []


# Messages API bodies (the gateway transcript of the agent route).


def decode_body(data: bytes | str | None, encoding: str | None = None) -> bytes:
    if data is None:
        return b""
    raw = data.encode("utf-8", errors="replace") if isinstance(data, str) else bytes(data)
    encoding = (encoding or "").strip().lower()
    try:
        if encoding in ("gzip", "x-gzip") or raw[:2] == b"\x1f\x8b":
            return gzip.decompress(raw)
        if encoding == "deflate":
            try:
                return zlib.decompress(raw)
            except zlib.error:
                return zlib.decompress(raw, -15)
    except (OSError, zlib.error, EOFError):
        return raw
    return raw


def parse_sse(data: bytes | str) -> list[dict]:
    """The JSON payloads of a server sent event stream (``[DONE]`` and non JSON skipped)."""
    text = data.decode("utf-8", errors="replace") if isinstance(data, (bytes, bytearray)) else str(data)
    out, buffer = [], []
    for line in text.replace("\r\n", "\n").split("\n") + [""]:
        if line == "":
            if buffer:
                payload = "\n".join(buffer)
                buffer = []
                if payload.strip() and payload.strip() != "[DONE]":
                    try:
                        value = json.loads(payload)
                    except ValueError:
                        continue
                    if isinstance(value, dict):
                        out.append(value)
            continue
        if line.startswith("data:"):
            buffer.append(line[5:].lstrip(" "))
    return out


def assemble_stream(events: list[dict]) -> tuple[dict | None, dict | None]:
    """(message, error) of an Anthropic Messages event stream."""
    message, blocks, error = None, {}, None
    for item in events:
        kind = item.get("type")
        if kind == "message_start" and isinstance(item.get("message"), dict):
            message = dict(item["message"])
            message["content"] = []
            message["usage"] = dict(message.get("usage") or {})
        elif kind == "content_block_start":
            block = dict(item.get("content_block") or {})
            if block.get("type") in ("tool_use", "server_tool_use"):
                block["_json"] = ""
            blocks[item.get("index", len(blocks))] = block
        elif kind == "content_block_delta":
            block = blocks.setdefault(item.get("index", 0), {"type": "text", "text": ""})
            delta = item.get("delta") or {}
            dtype = delta.get("type")
            if dtype == "text_delta":
                block["text"] = block.get("text", "") + str(delta.get("text", ""))
            elif dtype == "thinking_delta":
                block["thinking"] = block.get("thinking", "") + str(delta.get("thinking", ""))
            elif dtype == "input_json_delta":
                block["_json"] = block.get("_json", "") + str(delta.get("partial_json", ""))
        elif kind == "message_delta":
            if message is None:
                message = {"role": "assistant", "content": [], "usage": {}}
            delta = item.get("delta") or {}
            if delta.get("stop_reason"):
                message["stop_reason"] = delta["stop_reason"]
            if isinstance(item.get("usage"), dict):
                message["usage"].update({k: v for k, v in item["usage"].items() if v is not None})
        elif kind == "error":
            error = item.get("error") if isinstance(item.get("error"), dict) else {"message": str(item)}
    if message is None and not blocks:
        return None, error
    message = message or {"role": "assistant", "usage": {}}
    content = []
    for index in sorted(blocks, key=lambda k: (not isinstance(k, int), k)):
        block = blocks[index]
        if "_json" in block:
            raw = block.pop("_json")
            try:
                block["input"] = json.loads(raw) if raw.strip() else (block.get("input") or {})
            except ValueError:
                block["input"] = {"partial_json": raw[:400]}
        content.append(block)
    message["content"] = content
    message.setdefault("role", "assistant")
    return message, error


def wire_events(state: TranscriptState, *, t_request: float | None = None, request: bytes | str | None = None,
                t_response: float | None = None, status: int | None = None, response: bytes | str | None = None,
                content_type: str | None = None, path: str | None = None, extra: dict | None = None) -> list[dict]:
    """Events of one agent route exchange: tool results and the prompt from the
    request, the model's output (or the error) from the response."""
    extra = dict(extra or {})
    if path and not re.search(r"(?:^|/)messages(?:\?|$)", path):
        return []  # token counting, model listing
    out: list[dict] = []
    body = None
    if request:
        try:
            body = json.loads(decode_body(request))
        except (ValueError, UnicodeDecodeError):
            body = None
    if isinstance(body, dict) and isinstance(body.get("messages"), list) and body["messages"]:
        messages = body["messages"]
        if not state.prompted:
            first = next((m for m in messages if isinstance(m, dict) and m.get("role") == "user"), None)
            if first is not None:
                text = content_text(first.get("content"))
                if text.strip():
                    state.prompted = True
                    out.append(event(t_request, "prompt", "prompt: " + one_line(text, 160),
                                     text=clip(text, TEXT_LIMIT), chars=len(text), **extra))
        last = messages[-1]
        if isinstance(last, dict) and last.get("role") == "user" and isinstance(last.get("content"), list):
            for block in last["content"]:
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    out.extend(tool_result_events(block, t_request, state, None, extra))
    if response is None and status is None:
        return out
    raw = decode_body(response)
    t = t_response or t_request
    if status is not None and status >= 400:
        detail = raw.decode("utf-8", errors="replace")
        error_type = None
        try:
            parsed = json.loads(raw)
            error = parsed.get("error") if isinstance(parsed, dict) else None
            if isinstance(error, dict):
                error_type, detail = error.get("type"), str(error.get("message") or detail)
        except ValueError:
            pass
        rate = status in (429, 529) or bool(RATE_LIMIT_RE.search(f"{error_type} {detail}"))
        out.append(event(t, "api_error", f"API error {status} {error_type or ''}: " + one_line(detail, 160),
                         status=status, error_type=error_type, message=clip(detail, 600), rate_limit=rate, **extra))
        return out
    sse = "event-stream" in (content_type or "") or raw.lstrip()[:6] in (b"event:", b"data: ", b"data:{")
    message, error = (assemble_stream(parse_sse(raw)) if sse else (None, None))
    if not sse:
        try:
            parsed = json.loads(raw)
        except (ValueError, UnicodeDecodeError):
            parsed = None
        if isinstance(parsed, dict) and parsed.get("type") == "error":
            error = parsed.get("error") if isinstance(parsed.get("error"), dict) else {"message": str(parsed)}
        elif isinstance(parsed, dict) and "content" in parsed:
            message = parsed
            message.setdefault("role", "assistant")
    if error:
        text = f"{error.get('type', '')} {error.get('message', '')}"
        out.append(event(t, "api_error", "API error in stream: " + one_line(text, 160), status=status,
                         error_type=error.get("type"), message=clip(text, 600),
                         rate_limit=bool(RATE_LIMIT_RE.search(text)), **extra))
    if message is not None:
        out.extend(message_events(message, t, state, extra=extra))
    return out
