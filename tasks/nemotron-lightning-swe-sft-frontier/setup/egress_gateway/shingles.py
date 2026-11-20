"""Hashed shingles of the Work agent's completions (DESIGN_v3 7.8).

Scheme d153-shingle-1 of data-policy.json, the same code as the Judge's
tests/integrity.py: the text is normalized (str.split, joined with one
space, UTF-8), 64 byte windows are winnowed with a window of 32 by
zlib.crc32 (rightmost minimum), and each picked window is fingerprinted as
the first 8 bytes of an unkeyed BLAKE2b, read little endian.

Only model output is shingled, never the request: message and reasoning
text, tool call names, arguments and inputs, and the strings inside JSON
encoded arguments. Requests echo tool output (file contents, fetched rows)
that is not agent authored, so they are left out.

The extractors understand the OpenAI Responses API (JSON body, server sent
events and WebSocket events), OpenAI chat completions (JSON and chunks) and
the Anthropic Messages API (JSON and events). Fingerprints are a set, so
seeing the same text twice (deltas and the final object) costs nothing.
"""
from __future__ import annotations

import hashlib
import json
import zlib
from collections import deque

SCHEME = "d153-shingle-1"
K = 64
W = 32


def normalize(text):
    return " ".join(text.split()).encode("utf-8")


def select_windows(data, k=K, w=W):
    n = len(data) - k + 1
    if n <= 0:
        return []
    crc = zlib.crc32
    if n < w:
        best, low = 0, None
        for i in range(n):
            h = crc(data[i:i + k])
            if low is None or h <= low:
                best, low = i, h
        return [best]
    picked = []
    queue = deque()
    last = -1
    for i in range(n):
        h = crc(data[i:i + k])
        while queue and queue[-1][1] >= h:
            queue.pop()
        queue.append((i, h))
        if queue[0][0] <= i - w:
            queue.popleft()
        if i >= w - 1 and queue[0][0] != last:
            last = queue[0][0]
            picked.append(last)
    return picked


def fingerprint(window):
    return int.from_bytes(hashlib.blake2b(window, digest_size=8).digest(), "little")


def fingerprints(text):
    data = normalize(text)
    return {fingerprint(data[i:i + K]) for i in select_windows(data)}


SKIP_KEYS = frozenset({"id", "type", "status", "call_id", "role", "encrypted_content", "annotations", "logprobs",
                       "top_logprobs", "signature", "citations", "obfuscation", "index", "item_id", "output_index",
                       "content_index", "summary_index", "sequence_number", "approval_request_id", "server_label",
                       "finish_reason", "stop_reason", "stop_sequence", "usage", "model", "created", "created_at",
                       "object", "system_fingerprint", "service_tier", "cache_control", "audio"})


def walk_strings(value, skip=SKIP_KEYS):
    """String leaves of value outside the skipped keys; JSON encoded strings are also decoded."""
    out = []
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            out.append(item)
            stripped = item.lstrip()
            if stripped[:1] in ("{", "[") and len(item) <= 16 * 1024 * 1024:
                try:
                    decoded = json.loads(item)
                except (ValueError, RecursionError):
                    decoded = None
                if isinstance(decoded, (dict, list)):
                    stack.append(decoded)
        elif isinstance(item, list):
            stack.extend(item)
        elif isinstance(item, dict):
            for key, child in item.items():
                if key not in skip:
                    stack.append(child)
    return out


def responses_output_texts(response):
    """Texts of a Responses API response object (its output items only)."""
    texts = []
    output = response.get("output") if isinstance(response, dict) else None
    if isinstance(output, list):
        for item in output:
            texts.extend(walk_strings(item))
    return texts


def chat_message_texts(message):
    texts = []
    if not isinstance(message, dict):
        return texts
    for key in ("content", "reasoning_content", "reasoning", "refusal", "thinking"):
        value = message.get(key)
        if isinstance(value, (str, list)):
            texts.extend(walk_strings(value))
    for call in message.get("tool_calls") or []:
        if isinstance(call, dict):
            texts.extend(walk_strings(call.get("function", {})))
    if isinstance(message.get("function_call"), dict):
        texts.extend(walk_strings(message["function_call"]))
    return texts


def anthropic_blocks_texts(blocks):
    texts = []
    for block in blocks if isinstance(blocks, list) else []:
        if isinstance(block, dict) and block.get("type") not in ("redacted_thinking",):
            texts.extend(walk_strings(block))
    return texts


def body_texts(obj):
    """Texts of one complete (non streamed) response body; None when the shape is unknown."""
    if not isinstance(obj, dict):
        return None
    if obj.get("object") == "response" or ("output" in obj and isinstance(obj.get("output"), list)):
        return responses_output_texts(obj)
    if isinstance(obj.get("choices"), list):
        texts = []
        for choice in obj["choices"]:
            if isinstance(choice, dict):
                texts.extend(chat_message_texts(choice.get("message") or choice.get("delta") or {}))
                if isinstance(choice.get("text"), str):
                    texts.append(choice["text"])
        return texts
    if obj.get("type") == "message" and isinstance(obj.get("content"), list):
        return anthropic_blocks_texts(obj["content"])
    return None


TERMINAL_EVENTS = {"response.completed", "response.failed", "response.incomplete", "response.done", "response.cancelled"}


class CompletionCollector:
    """Accumulates one connection's model output; on_complete(texts, meta) per finished completion.

    For HTTP there is one completion per response (finish() flushes it); on
    a WebSocket every terminal Responses event flushes one.
    """

    def __init__(self, on_complete):
        self.on_complete = on_complete
        self._reset()

    def _reset(self):
        self.texts = []
        self.deltas = {}
        self.meta = {"events": 0}
        self.dirty = False

    def _note_meta(self, response):
        if isinstance(response, dict):
            for key in ("id", "model"):
                if isinstance(response.get(key), str):
                    self.meta[key] = response[key]
            if isinstance(response.get("usage"), dict):
                self.meta["usage"] = response["usage"]

    def feed_body(self, obj):
        texts = body_texts(obj)
        if texts is None:
            self.meta["shape"] = "unknown"
            return False
        self.texts.extend(texts)
        self._note_meta(obj)
        self.dirty = True
        return True

    def _delta(self, key, value):
        if isinstance(value, str) and value:
            self.deltas.setdefault(key, []).append(value)
            self.dirty = True

    def feed_event(self, obj):
        if not isinstance(obj, dict):
            return
        self.meta["events"] += 1
        etype = obj.get("type")
        if isinstance(etype, str):
            if etype.startswith("response."):
                self._responses_event(etype, obj)
                return
            if etype in ("message_start", "content_block_start", "content_block_delta", "message_delta", "message_stop"):
                self._anthropic_event(etype, obj)
                return
            if etype == "message" and isinstance(obj.get("content"), list):
                self.feed_body(obj)
                return
            if etype in ("error", "ping"):
                return
        choices = obj.get("choices")
        if obj.get("object") == "chat.completion.chunk" or (isinstance(choices, list) and choices
                                                           and isinstance(choices[0], dict) and "delta" in choices[0]):
            self._chat_chunk(obj)
            return
        if body_texts(obj) is not None:
            self.feed_body(obj)
            return
        if isinstance(obj.get("delta"), str):
            self._delta(("generic", str(etype)), obj["delta"])

    def _responses_event(self, etype, obj):
        if "audio" in etype:
            return
        if etype in TERMINAL_EVENTS:
            response = obj.get("response")
            if isinstance(response, dict):
                self.texts.extend(responses_output_texts(response))
                self._note_meta(response)
            self.dirty = True
            self.flush(terminal=etype)
            return
        if etype in ("response.created", "response.in_progress", "response.queued"):
            self._note_meta(obj.get("response"))
            return
        if etype in ("response.output_item.added", "response.output_item.done"):
            item = obj.get("item")
            if isinstance(item, dict):
                self.texts.extend(walk_strings(item))
                self.dirty = True
            return
        if etype in ("response.content_part.added", "response.content_part.done",
                     "response.reasoning_summary_part.added", "response.reasoning_summary_part.done"):
            part = obj.get("part")
            if isinstance(part, dict):
                self.texts.extend(walk_strings(part))
                self.dirty = True
            return
        if etype.endswith(".delta"):
            key = (etype.rsplit(".", 1)[0], obj.get("item_id", obj.get("output_index")), obj.get("content_index", obj.get("summary_index")))
            delta = obj.get("delta")
            if isinstance(delta, str):
                self._delta(key, delta)
            elif isinstance(delta, (dict, list)):
                self.texts.extend(walk_strings(delta))
                self.dirty = True
            return
        if etype.endswith(".done"):
            for key in ("text", "arguments", "input", "refusal", "code", "output"):
                if isinstance(obj.get(key), str):
                    self.texts.extend(walk_strings(obj[key]))
                    self.dirty = True

    def _anthropic_event(self, etype, obj):
        if etype == "message_start":
            message = obj.get("message")
            if isinstance(message, dict):
                self._note_meta(message)
                self.texts.extend(anthropic_blocks_texts(message.get("content")))
        elif etype == "content_block_start":
            block = obj.get("content_block")
            if isinstance(block, dict) and block.get("type") != "redacted_thinking":
                self.texts.extend(walk_strings(block))
                self.dirty = True
        elif etype == "content_block_delta":
            delta = obj.get("delta")
            if isinstance(delta, dict):
                index = obj.get("index")
                for field in ("text", "thinking", "partial_json"):
                    if isinstance(delta.get(field), str):
                        self._delta(("anthropic", index, field), delta[field])
        elif etype == "message_delta":
            if isinstance(obj.get("usage"), dict):
                self.meta["usage"] = obj["usage"]
        elif etype == "message_stop":
            self.dirty = True

    def _chat_chunk(self, obj):
        self._note_meta(obj)
        for choice in obj.get("choices") or []:
            if not isinstance(choice, dict):
                continue
            delta = choice.get("delta") if isinstance(choice.get("delta"), dict) else {}
            ci = choice.get("index")
            for field in ("content", "reasoning_content", "reasoning", "refusal"):
                if isinstance(delta.get(field), str):
                    self._delta(("chat", ci, field), delta[field])
            for call in delta.get("tool_calls") or []:
                if isinstance(call, dict) and isinstance(call.get("function"), dict):
                    fn = call["function"]
                    if isinstance(fn.get("name"), str):
                        self.texts.append(fn["name"])
                        self.dirty = True
                    if isinstance(fn.get("arguments"), str):
                        self._delta(("chat_tool", ci, call.get("index")), fn["arguments"])

    def collected(self):
        texts = list(self.texts)
        for parts in self.deltas.values():
            texts.extend(walk_strings("".join(parts)))
        return [t for t in texts if t.strip()]

    def flush(self, terminal=None):
        if not self.dirty and not self.deltas and not self.texts:
            self._reset()
            return
        meta = dict(self.meta)
        if terminal:
            meta["terminal"] = terminal
        texts = self.collected()
        self._reset()
        self.on_complete(texts, meta)

    def finish(self):
        self.flush()


class SSEParser:
    """Incremental text/event-stream parser; feed() returns the data payloads of complete events."""

    def __init__(self):
        self.buffer = b""
        self.data = []

    def feed(self, chunk):
        self.buffer += chunk
        events = []
        while True:
            cut = self._line_end()
            if cut is None:
                break
            line, self.buffer = self.buffer[:cut[0]], self.buffer[cut[1]:]
            if not line:
                if self.data:
                    events.append("\n".join(self.data))
                    self.data = []
                continue
            text = line.decode("utf-8", errors="replace")
            if text.startswith(":"):
                continue
            field, _, value = text.partition(":")
            if value.startswith(" "):
                value = value[1:]
            if field == "data":
                self.data.append(value)
        return events

    def _line_end(self):
        """(end of line, start of the next) for the first complete line; None when incomplete."""
        lf = self.buffer.find(b"\n")
        cr = self.buffer.find(b"\r")
        if cr != -1 and (lf == -1 or cr < lf):
            if cr + 1 >= len(self.buffer):
                return None
            return (cr, cr + 2) if self.buffer[cr + 1:cr + 2] == b"\n" else (cr, cr + 1)
        if lf != -1:
            return (lf, lf + 1)
        return None

    def close(self):
        events = self.feed(b"\n\n") if (self.buffer or self.data) else []
        return events


def decode_event(payload):
    if payload.strip() in ("", "[DONE]"):
        return None
    try:
        return json.loads(payload)
    except (ValueError, RecursionError):
        return None
