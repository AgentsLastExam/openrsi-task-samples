#!/usr/bin/env python3
"""Check the stub's response bodies against vLLM 0.26.0's own code (M1 rig).

Runs in a CPU venv with ``vllm==0.26.0`` (no GPU, no engine): for every
generation text the rig's scripts produce (plus edge cases), it parses the
text with vLLM's composed parser for ``--reasoning-parser nemotron_v3
--tool-call-parser qwen3_coder --enable-auto-tool-choice`` and the model's
tokenizer, builds ``ChatCompletionResponse`` exactly as
``chat_completion_full_generator`` does (``serving.py:892-1078``) and
renders it with Starlette ``JSONResponse``. The same text goes through
``stub_model.chat_completion``. The two bodies must be byte equal once the
random parts (tool call ids) are aligned and ``created``, ``id`` and
``usage`` are set equal. The 400 context error body is checked against
``create_error_response`` of the real ``VLLMValidationError``.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import stub_model  # noqa: E402
import stub_scripts  # noqa: E402

OH_TOOLS = [
    {"type": "function", "function": {"name": "terminal", "description": "run", "parameters": {
        "type": "object", "properties": {
            "command": {"type": "string"}, "is_input": {"type": "boolean"},
            "timeout": {"anyOf": [{"type": "number"}, {"type": "null"}]},
            "reset": {"type": "boolean"},
            "security_risk": {"type": "string", "enum": ["LOW", "MEDIUM", "HIGH"]}},
        "required": ["command", "security_risk"]}}},
    {"type": "function", "function": {"name": "file_editor", "description": "edit", "parameters": {
        "type": "object", "properties": {
            "command": {"type": "string", "enum": ["view", "create", "str_replace", "insert", "undo_edit"]},
            "path": {"type": "string"},
            "view_range": {"anyOf": [{"type": "array", "items": {"type": "integer"}}, {"type": "null"}]},
            "security_risk": {"type": "string", "enum": ["LOW", "MEDIUM", "HIGH"]}},
        "required": ["command", "path", "security_risk"]}}},
    {"type": "function", "function": {"name": "finish", "description": "done", "parameters": {
        "type": "object", "properties": {"message": {"type": "string"}}, "required": ["message"]}}},
]

EDGE_TEXTS = [
    "Only reasoning, no close tag",
    "Reasoning\n</think>\n\nPlain answer with trailing space ",
    "Reasoning\n</think>\n\n<tool_call>\n<function=terminal>\n<parameter=command>\nls -la\n</parameter>\n</function>\n</tool_call>",
    "Reasoning\n</think>\n\nSome text first\n<tool_call>\n<function=terminal>\n<parameter=command>\necho a\n</parameter>\n<parameter=is_input>\nfalse\n</parameter>\n</function>\n</tool_call>\n<tool_call>\n<function=finish>\n<parameter=message>\nbye\n</parameter>\n</function>\n</tool_call>",
    "Reasoning without close then a call <tool_call>\n<function=terminal>\n<parameter=command>\npwd\n</parameter>\n</function>\n</tool_call>",
    "Unicode reasoning é中\n</think>\n\n{\"analysis\": \"é\", \"plan\": \"x\", \"commands\": [], \"task_complete\": true}",
]


def texts(tools_request) -> list[tuple[str, dict]]:
    out = []
    oh = stub_scripts.openhands_script()
    for step in oh["steps"]:
        if "error" not in step:
            out.append((stub_model.action_text(tools_request, step), tools_request))
    tb_request = {"model": "m", "messages": [{"role": "user", "content": "x"}]}
    tb = stub_scripts.terminus_script()
    for step in tb["steps"] + [tb["after"]]:
        if "error" not in step:
            out.append((stub_model.action_text(tb_request, step), tb_request))
    for text in EDGE_TEXTS:
        out.append((text, tools_request))
        out.append((text, tb_request))
    return out


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--tokenizer", required=True, help="directory with tokenizer files")
    parser.add_argument("--out", required=True)
    args = parser.parse_args(argv)

    import vllm
    from starlette.responses import JSONResponse
    from transformers import AutoTokenizer
    from vllm.entrypoints.chat_utils import make_tool_call_id  # noqa: F401
    from vllm.entrypoints.openai.chat_completion.protocol import (
        ChatCompletionRequest, ChatCompletionResponse, ChatCompletionResponseChoice, ChatMessage)
    from vllm.entrypoints.openai.engine.protocol import ToolCall, UsageInfo
    from vllm.entrypoints.serve.utils.error_response import create_error_response
    from vllm.exceptions import VLLMValidationError
    from vllm.parser import ParserManager
    from vllm.renderers.params import TokenizeParams

    tokenizer = AutoTokenizer.from_pretrained(args.tokenizer)
    parser_cls = ParserManager.get_parser(tool_parser_name="qwen3_coder", reasoning_parser_name="nemotron_v3",
                                          enable_auto_tools=True, model_name="nemotron")
    model_config = SimpleNamespace(hf_text_config=SimpleNamespace(model_type="nemotron_h"), hf_overrides=None,
                                   model="nemotron")
    tools_request = {"model": "m", "messages": [{"role": "user", "content": "x"}], "tools": OH_TOOLS,
                     "chat_template_kwargs": {"enable_thinking": True}}
    results = []
    golden = []
    ids = stub_model.Ids(7)
    for index, (text, body) in enumerate(texts(tools_request)):
        request = ChatCompletionRequest.model_validate(body)
        p = parser_cls(tokenizer, request.tools, chat_template_kwargs=body.get("chat_template_kwargs") or {},
                       model_config=model_config)
        token_ids = tokenizer.encode(text, add_special_tokens=False)
        reasoning, content, tool_calls = p.parse(text, request, enable_auto_tools=True, model_output_token_ids=token_ids)
        if request.tools and (request.tool_choice in ("auto", None)) and tool_calls:
            message = ChatMessage(role="assistant", reasoning=reasoning, content=content,
                                  tool_calls=[ToolCall(id=tc.id or make_tool_call_id(), function=tc) for tc in tool_calls])
            finish = "tool_calls"
        else:
            message = ChatMessage(role="assistant", reasoning=reasoning, content=content)
            finish = "stop"
        usage = UsageInfo(prompt_tokens=11, completion_tokens=7, total_tokens=18)
        usage.prompt_tokens_details = None
        response = ChatCompletionResponse(
            id="chatcmpl-fixed", created=1, model="served",
            choices=[ChatCompletionResponseChoice(index=0, message=message, logprobs=None, finish_reason=finish,
                                                  stop_reason=None, token_ids=None, routed_experts=None)],
            usage=usage, system_fingerprint=None, prompt_logprobs=None, prompt_token_ids=None, prompt_text=None,
            kv_transfer_params=None, ec_transfer_params=None, metrics=None)
        starlette_bytes = JSONResponse(content=response.model_dump()).body
        vllm_body = json.loads(starlette_bytes)
        # The stub's renderer is Starlette's for this content, byte for byte.
        render_equal = stub_model.render_json(vllm_body) == starlette_bytes
        stub_body = stub_model.chat_completion(body, text, ids=ids, model="served", request_id="fixed",
                                               prompt_tokens=11, created=1)
        stub_body["usage"]["completion_tokens"] = 7
        stub_body["usage"]["total_tokens"] = 18
        for v_call, s_call in zip(vllm_body["choices"][0]["message"].get("tool_calls", []),
                                  stub_body["choices"][0]["message"].get("tool_calls", []), strict=False):
            v_call["id"] = s_call["id"]
        v_bytes = stub_model.render_json(vllm_body)
        s_bytes = stub_model.render_json(stub_body)
        results.append({"index": index, "equal": v_bytes == s_bytes and render_equal, "text": text[:160],
                        **({} if v_bytes == s_bytes else {"vllm": vllm_body["choices"][0], "stub": stub_body["choices"][0]})})
        if text in EDGE_TEXTS:
            # Golden bodies for the offline test: vLLM's own bytes, with the
            # stub's tool call ids (seeded Ids(7) in this order).
            golden.append({"text": text, "request": body, "vllm_body": v_bytes.decode("utf-8")})
    # the 400 body: the real exception through the real error helper
    error = VLLMValidationError(
        "This model's maximum context length is 262144 tokens. However, you requested 0 output tokens and "
        "your prompt contains at least 262145 input tokens, for a total of at least 262145 tokens. Please "
        "reduce the length of the input prompt or the number of requested output tokens.",
        parameter="input_tokens", value=262145)
    real = json.loads(JSONResponse(content=create_error_response(error).model_dump(), status_code=400).body)
    _, stub_error = stub_model.context_length_error({})
    # the message template itself, from the real validator
    params = TokenizeParams(max_total_tokens=262144, max_output_tokens=0, max_total_tokens_param="max_model_len",
                            max_output_tokens_param="max_tokens")
    try:
        params._token_len_check(None, list(range(262145)))
        template_error = None
    except VLLMValidationError as exc:
        template_error = json.loads(JSONResponse(content=create_error_response(exc).model_dump()).body)
    summary = {
        "vllm_version": vllm.__version__,
        "cases": len(results),
        "equal": sum(1 for r in results if r["equal"]),
        "context_error_equal": real == stub_error and template_error == stub_error,
        "context_error": {"stub": stub_error, "vllm_validator": template_error},
        "mismatches": [r for r in results if not r["equal"]][:20],
        "tokenizer": args.tokenizer.rstrip("/").split("/")[-1],
        "golden": golden,
    }
    Path(args.out).write_text(json.dumps(summary, indent=1))
    print(json.dumps({k: summary[k] for k in ("vllm_version", "cases", "equal", "context_error_equal")}))
    return 0 if summary["equal"] == summary["cases"] and summary["context_error_equal"] else 1


if __name__ == "__main__":
    sys.exit(main())
