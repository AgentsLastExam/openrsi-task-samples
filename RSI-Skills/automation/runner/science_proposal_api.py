"""Science admission through Responses API; publication remains controller-owned."""
from __future__ import annotations

import argparse
import base64
from functools import partial
import json
import os
from pathlib import Path
import sys
import time
from urllib.parse import urlsplit

from openai import APIConnectionError, APIStatusError, OpenAI

from automation.discussion_task.science_proposal_review import ROOT, validate_result
from automation.discussion_task.intake_routing import is_benchmark
from automation.runner.openai_retry import retry_openai
from automation.runner.provider_errors import failure_kind, service_message

MODEL = "gpt-6.1-sol"
EFFORT = "xhigh"
MAX_OUTPUT_TOKENS = 32_768  # Same response budget as General proposal review.


class ReviewIncomplete(RuntimeError):
    def __init__(self, message, kind="runtime"):
        super().__init__(message)
        self.kind = kind


def build_input(workspace: Path):
    run = workspace / "run"
    # No proposal/evidence text truncation. The service must reject an oversized
    # request rather than silently reviewing only part of the proposal.
    content = [{"type": "input_text", "text": json.dumps({
        "research_purpose": (ROOT / "automation/prompts/science-research-purpose.md").read_text().strip(),
        "proposal": json.loads((run / "proposal.json").read_text()),
        "science_contract": ((run / "science-contract.yaml").read_text()
                             if (run / "science-contract.yaml").is_file() else None),
        "evidence_index": json.loads((run / "evidence-index.json").read_text()),
    }, ensure_ascii=False)}]
    index = json.loads((run / "evidence-index.json").read_text())
    for record in index:
        if record.get("status") != "available":
            continue
        path = (workspace / record["path"]).resolve(strict=True)
        if not path.is_relative_to((run / "evidence").resolve()) or not path.is_file():
            raise ValueError("Prepared evidence path is outside the evidence directory")
        if record["kind"] == "image":
            media_type = {".png": "image/png", ".jpg": "image/jpeg", ".gif": "image/gif", ".webp": "image/webp"}[path.suffix]
            content.append({"type": "input_text", "text": "Attached image source: " + record["source"]})
            content.append({"type": "input_image", "image_url": f"data:{media_type};base64," + base64.b64encode(path.read_bytes()).decode()})
        else:
            content.append({"type": "input_text", "text": json.dumps({
                "source": record, "contents": path.read_text(encoding="utf-8")}, ensure_ascii=False)})
    return [{"role": "user", "content": content}]


def review_request(workspace: Path, *, model=MODEL, effort=EFFORT):
    instructions = (ROOT / "automation/prompts/science-proposal-review.md").read_text()
    proposal = json.loads((workspace / "run/proposal.json").read_text())
    route = "benchmark" if is_benchmark(proposal["body"]) else "discovery"
    instructions += "\n\n" + (ROOT / f"automation/prompts/science-proposal-review-{route}.md").read_text()
    rubric = (ROOT / "rubrics/science-proposal.md").read_text()
    rubric += "\n\n" + (ROOT / f"rubrics/science-proposal-{route}.md").read_text()
    schema = json.loads((ROOT / "automation/schemas/openai/science-proposal-review.schema.json").read_text())
    return dict(model=model, reasoning={"effort": effort},
                instructions=instructions + "\n\n# Trusted admission rubric\n\n" + rubric,
                input=build_input(workspace), tools=[{"type": "web_search", "search_context_size": "high"}],
                tool_choice="required", text={"format": {"type": "json_schema", "name": "science_proposal_review",
                                                           "strict": True, "schema": schema}},
                max_output_tokens=MAX_OUTPUT_TOKENS, store=False)


def parse_response(response):
    for item in response.output or []:
        if getattr(item, "type", None) == "message":
            for block in item.content:
                if getattr(block, "type", None) == "refusal":
                    raise ReviewIncomplete(block.refusal, "provider_refusal")
    if response.status != "completed":
        error = getattr(response, "error", None)
        message = getattr(error, "message", None)
        raise ReviewIncomplete(message or "Model response was incomplete; no scientific decision was recorded.", "provider")
    # output_text concatenates intermediate assistant commentary and the final
    # answer. Use typed message boundaries, never extract JSON from arbitrary text.
    messages = [item for item in response.output or []
                if getattr(item, "type", None) == "message"
                and getattr(item, "role", None) == "assistant"]
    finals = [item for item in messages if getattr(item, "phase", None) == "final_answer"]
    if len(finals) > 1:
        raise ReviewIncomplete("Multiple final review messages; no decision was recorded.")
    final = finals[0] if finals else (messages[-1] if messages else None)
    if (final is None or getattr(final, "status", None) != "completed"
            or getattr(final, "phase", None) == "commentary"):
        raise ReviewIncomplete("No completed final review message was returned.", "provider")
    text = "".join(block.text for block in final.content if getattr(block, "type", None) == "output_text")
    if not text.strip():
        raise ReviewIncomplete("The final review message has no text.", "provider")
    try:
        result = json.loads(text)
    except ValueError as error:
        raise ReviewIncomplete("The final review message was not valid structured JSON; no decision was recorded.") from error
    validate_result(result)
    return result


def run_review(workspace: Path, controller: Path, *, client, metadata=None):
    controller.mkdir(mode=0o700, parents=True, exist_ok=True)
    destination = controller / "proposal-review.json"
    destination.unlink(missing_ok=True)
    (controller / "workflow-error.json").unlink(missing_ok=True)
    started = time.monotonic()
    request = review_request(workspace)
    selected_model = {"model": MODEL, "effort": EFFORT}
    print(f"Science review model={MODEL}/{EFFORT}; model fallback paused", flush=True)
    response = retry_openai(partial(client.responses.create, **request))
    if metadata is not None:
        metadata.update(model=selected_model["model"], reasoning_effort=selected_model["effort"])
    usage = getattr(response, "usage", None)
    print("Science review usage: " + json.dumps({
        "requested_model": selected_model["model"], "returned_model": getattr(response, "model", None),
        "effort": selected_model["effort"], "elapsed_seconds": round(time.monotonic() - started, 2),
        "usage": usage.model_dump() if usage is not None else None,
        "web_search_calls": sum(getattr(item, "type", None) == "web_search_call"
                                for item in response.output or []),
    }), flush=True)
    # Private evidence for maintainer diagnosis; never print the response to CI logs.
    (controller / "proposal-review-response.json").write_text(response.model_dump_json() + "\n")
    result = parse_response(response)
    temporary = controller / "proposal-review.tmp"
    temporary.write_text(json.dumps(result, ensure_ascii=False) + "\n")
    temporary.replace(destination)
    return result


def record_failure(controller, error):
    kind = "runtime"
    message = ""
    if isinstance(error, APIStatusError):
        kind = failure_kind(error)
        message = service_message(error)
    elif isinstance(error, APIConnectionError):
        kind = "provider_transient"
    elif isinstance(error, ReviewIncomplete):
        kind, message = error.kind, str(error)
    controller.mkdir(mode=0o700, parents=True, exist_ok=True)
    (controller / "workflow-error.json").write_text(json.dumps({
        "command": "responses.proposal-review", "failure_kind": kind,
        "service_message": message,
    }) + "\n")


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--controller", type=Path, required=True)
    args = parser.parse_args(argv)
    os.umask(0o077)
    try:
        key = os.environ.get("OPENAI_API_KEY", "")
        base_url = os.environ.get("OPENAI_BASE_URL", "")
        parsed = urlsplit(base_url)
        if not key or parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError("Configure RUBRIC_API_KEY and an HTTPS RUBRIC_BASE_URL")
        with OpenAI(api_key=key, base_url=base_url, max_retries=0, timeout=600) as client:
            run_review(args.workspace, args.controller, client=client)
        print("Science Responses review completed and validated; publication remains a separate controller step.")
        return 0
    except (APIConnectionError, APIStatusError, ReviewIncomplete, ValueError, OSError, KeyError) as error:
        record_failure(args.controller, error)
        print("Science Responses review did not complete; diagnostic recorded for the controller.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
