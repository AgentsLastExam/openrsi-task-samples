#!/usr/bin/env python3
"""Build ``setup/m1/fixtures/`` from rig recordings (standard library only).

Inputs are the outputs of ``nel_run.py record-oh`` and ``record-tb`` (the
recording relay's ``client.jsonl``: what the scaffold sent to the adapter
proxy and what it got back, bytes exact; the stub's ``upstream.jsonl``:
what the proxy sent upstream). Outputs, each with a sha256 line in
``SHA256SUMS``:

* ``openhands/client.jsonl.xz``, ``openhands/upstream.jsonl.xz``
* ``terminus/client.jsonl.xz``, ``terminus/upstream.jsonl.xz``
* ``derived/system_variants.jsonl.xz``: synthetic variants of recorded
  client requests for the chain cases no scaffold produced (system content
  as a list of text parts, a second system message), each naming its
  source record and the transformation; never presented as recorded.
* ``manifest.json``: provenance (pins, sha256 of the recipe, prompt,
  template, scripts and stub, the captured proxy arguments' interceptor
  list), counts, and the case index the WP1 chain test uses (records at
  turns 159, 160, 189, 190, 200 and 201 of a session, the 400 context
  errors, the summarization calls, tool id and content hash replay
  candidates).

The builder refuses inputs that contain site strings given with
``--forbid`` (cluster, host, account and path names) so they never reach
the repository.
"""

from __future__ import annotations

import argparse
import base64
import copy
import hashlib
import json
import lzma
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from common import PINS, sha256_bytes  # noqa: E402

FIXTURES = HERE / "fixtures"
SESSION = re.compile(r"^/s/([0-9a-f]+)(/.*)?$")
CASE_TURNS = (159, 160, 189, 190, 200, 201)


def load(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def body_of(record: dict):
    try:
        return json.loads(base64.b64decode(record["body_b64"]))
    except ValueError:
        return None


def write_xz(path: Path, records: list[dict]) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = "".join(json.dumps(r, sort_keys=True, separators=(",", ":")) + "\n" for r in records).encode()
    # One long window: each request repeats the previous one plus a turn.
    packed = lzma.compress(data, format=lzma.FORMAT_XZ, filters=[
        {"id": lzma.FILTER_LZMA2, "preset": 9 | lzma.PRESET_EXTREME, "dict_size": 64 * 1024 * 1024}])
    path.write_bytes(packed)
    return sha256_bytes(packed)


def turn_index(records: list[dict]) -> list[dict]:
    """Per session request counter, as the proxy's turn_counter counts."""
    counts: dict[str, int] = {}
    index = []
    for record in records:
        match = SESSION.match(record["path"])
        sid = match.group(1) if match else None
        counts[sid] = counts.get(sid, 0) + 1
        index.append({"seq": record["seq"], "session": sid, "turn": counts[sid],
                      "status": record["response"]["status"]})
    return index


def replay_candidates(records: list[dict]) -> dict:
    tool_id, content_hash = [], []
    for record in records:
        body = body_of(record)
        if not isinstance(body, dict):
            continue
        assistants = [m for m in body.get("messages") or () if m.get("role") == "assistant"]
        if any(m.get("tool_calls") for m in assistants):
            tool_id.append(record["seq"])
        elif assistants:
            content_hash.append(record["seq"])
    return {"tool_id": tool_id, "content_hash": content_hash}


def system_shapes(records: list[dict]) -> dict:
    shapes = {}
    for record in records:
        body = body_of(record)
        if not isinstance(body, dict):
            continue
        systems = [m for m in body.get("messages") or () if m.get("role") == "system"]
        key = f"{len(systems)} system, " + ",".join(type(m.get("content")).__name__ for m in systems)
        shapes.setdefault(key, []).append(record["seq"])
    return {k: {"count": len(v), "first": v[0]} for k, v in shapes.items()}


def derive(records: list[dict], label: str) -> list[dict]:
    out = []
    for record in records[:3]:
        body = body_of(record)
        if not isinstance(body, dict):
            continue
        messages = body.get("messages") or []
        systems = [i for i, m in enumerate(messages) if m.get("role") == "system"]
        variants = []
        if systems:
            first = systems[0]
            content = messages[first]["content"]
            flipped = copy.deepcopy(body)
            if isinstance(content, str):
                flipped["messages"][first]["content"] = [{"type": "text", "text": content}]
                variants.append(("system content as a list of one text part", flipped))
            elif isinstance(content, list):
                text = "".join(p.get("text", "") for p in content if isinstance(p, dict))
                flipped["messages"][first]["content"] = text
                variants.append(("system content list joined to a string", flipped))
            twice = copy.deepcopy(body)
            twice["messages"].insert(first + 1, {"role": "system", "content": "Second system message (rig derived case)."})
            variants.append(("a second system message after the first", twice))
        else:
            added = copy.deepcopy(body)
            added["messages"].insert(0, {"role": "system", "content": "First system message (rig derived case)."})
            added["messages"].insert(1, {"role": "system", "content": [{"type": "text", "text": "Second, as a list."}]})
            variants.append(("two system messages added, one string and one list", added))
        for note, variant in variants:
            raw = json.dumps(variant).encode()
            out.append({
                "source": label, "source_seq": record["seq"], "transformation": note,
                "method": record["method"], "path": record["path"], "headers": record["headers"],
                "body_b64": base64.b64encode(raw).decode(), "body_sha256": sha256_bytes(raw),
                "derived": True,
            })
    return out


def scrub_check(paths: list[Path], forbid: list[str]) -> None:
    for path in paths:
        text = path.read_bytes()
        decoded = text.decode("utf-8", "replace")
        blobs = [decoded]
        for line in decoded.splitlines():
            try:
                record = json.loads(line)
            except ValueError:
                continue
            for key in ("body_b64",):
                if key in record:
                    blobs.append(base64.b64decode(record[key]).decode("utf-8", "replace"))
            response = record.get("response") or {}
            if "body_b64" in response:
                blobs.append(base64.b64decode(response["body_b64"]).decode("utf-8", "replace"))
        for word in forbid:
            if word and any(word in blob for blob in blobs):
                raise SystemExit(f"refusing: {path.name} contains a forbidden site string")


def file_sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--oh", required=True, help="record-oh output directory")
    parser.add_argument("--tb", required=True, help="record-tb output directory")
    parser.add_argument("--gym", required=True, help="Gym recipe layout root used for the recordings")
    parser.add_argument("--forbid", action="append", default=[])
    parser.add_argument("--fidelity", help="vllm_fidelity.py report to keep beside the fixtures")
    args = parser.parse_args(argv)
    oh, tb = Path(args.oh), Path(args.tb)
    sources = {
        "openhands/client": oh / "recording" / "client.jsonl",
        "openhands/upstream": oh / "recording" / "upstream.jsonl",
        "terminus/client": tb / "client.jsonl",
        "terminus/upstream": tb / "upstream.jsonl",
    }
    scrub_check(list(sources.values()), args.forbid)
    oh_meta = json.loads((oh / "record-oh.json").read_text())
    tb_meta = json.loads((tb / "record-tb.json").read_text())
    loaded = {name: load(path) for name, path in sources.items()}
    # The scaffold's traffic only: drop the rig's own readiness probes
    # (client side requests without a session prefix, stub health checks).
    dropped = {}
    for name in ("openhands/client", "terminus/client"):
        kept = [r for r in loaded[name] if SESSION.match(r["path"])]
        dropped[name] = len(loaded[name]) - len(kept)
        loaded[name] = kept
    for name in ("openhands/upstream", "terminus/upstream"):
        kept = [r for r in loaded[name] if r["method"] == "POST" and r["path"].rstrip("/").endswith("/chat/completions")]
        dropped[name] = len(loaded[name]) - len(kept)
        loaded[name] = kept
    sums = {}
    for name, records in loaded.items():
        sums[f"{name}.jsonl.xz"] = write_xz(FIXTURES / f"{name}.jsonl.xz", records)
    derived = derive(loaded["openhands/client"], "openhands/client") + derive(loaded["terminus/client"], "terminus/client")
    sums["derived/system_variants.jsonl.xz"] = write_xz(FIXTURES / "derived" / "system_variants.jsonl.xz", derived)
    gym = Path(args.gym) / "nemotron_recipes/lightning-3.5/instruct/nemo-evaluator"
    oh_turns = turn_index(loaded["openhands/client"])
    tb_turns = turn_index(loaded["terminus/client"])
    by_turn = {}
    for entry in oh_turns:
        if entry["turn"] in CASE_TURNS:
            by_turn.setdefault(str(entry["turn"]), []).append(entry)
    stub_scripts_text = (HERE / "stub_scripts.py").read_bytes()
    manifest = {
        "format": 1,
        "recorded": {"openhands": oh_meta.get("finished"), "terminus": tb_meta.get("finished")},
        "pins": {
            "nel_commit": PINS["nel"]["commit"],
            "harbor_wheel_sha256": PINS["harbor_wheel"]["sha256"],
            "served_model": PINS["served_model"],
            "cutoff_T": PINS["cutoff_T"],
            "swe_instance": PINS["images"]["swe"]["instance"],
            "swe_image": PINS["images"]["swe"]["ref"],
            "tb_task": PINS["images"]["tb"]["task"],
            "tb_image": PINS["images"]["tb"]["ref"],
        },
        "inputs_sha256": {
            "swebench-verified.yaml": file_sha(gym / "swebench-verified.yaml"),
            "terminal-bench-2.1.yaml": file_sha(gym / "terminal-bench-2.1.yaml"),
            "prompts/_openhands_system.yaml": file_sha(gym / "prompts" / "_openhands_system.yaml"),
            "prompts/swebench-instruction.md": file_sha(gym / "prompts" / "swebench-instruction.md"),
        },
        "rig_files_sha256_at_recording": {"openhands": oh_meta.get("rig_files_sha256"),
                                          "terminus": tb_meta.get("rig_files_sha256")},
        "rig_files_sha256_at_build": {"stub_scripts.py": sha256_bytes(stub_scripts_text),
                                      "stub_model.py": file_sha(HERE / "stub_model.py"),
                                      "recorder.py": file_sha(HERE / "recorder.py")},
        "proxy_interceptors": {
            "openhands": [spec.get("name") for spec in (oh_meta.get("proxy_kwargs") or {}).get("interceptor_specs") or ()],
            "terminus": [spec.get("name") for spec in (tb_meta.get("proxy_kwargs") or {}).get("interceptor_specs") or ()],
        },
        "proxy_arguments_sha256": {
            "openhands": sha256_bytes(json.dumps(oh_meta.get("proxy_kwargs"), sort_keys=True).encode()),
            "terminus": sha256_bytes(json.dumps(tb_meta.get("proxy_kwargs"), sort_keys=True).encode()),
        },
        "counts": {name: {"records": len(records),
                          "statuses": {str(s): sum(1 for r in records if r["response"]["status"] == s)
                                       for s in sorted({r["response"]["status"] for r in records})}}
                   for name, records in loaded.items()},
        "cases": {
            "openhands_turns": by_turn,
            "openhands_sessions": sorted({e["session"] for e in oh_turns if e["session"]}),
            "openhands_last_turn": max((e["turn"] for e in oh_turns), default=0),
            "terminus_context_errors": [e for e in tb_turns if e["status"] == 400],
            "terminus_summarization_steps": tb_meta.get("stub_steps"),
            "replay_candidates": {"openhands": replay_candidates(loaded["openhands/client"]),
                                  "terminus": replay_candidates(loaded["terminus/client"])},
            "system_shapes": {"openhands": system_shapes(loaded["openhands/client"]),
                              "terminus": system_shapes(loaded["terminus/client"])},
            "derived": len(derived),
        },
        "capture_bytes_per_episode": tb_meta.get("capture_bytes_per_episode"),
        "notes": [
            "client records: what the scaffold sent to the NeMo Evaluator adapter proxy and the bytes it got back",
            "upstream records: what that proxy sent to the stub model (vLLM 0.26.0 response format, verified byte equal on the rig against vLLM's own parser and protocol code)",
            "usage token counts and all timings come from the stub and are never model numbers",
            "derived records are synthetic and say so (derived: true)",
        ],
    }
    manifest["rig_probes_dropped"] = dropped
    if args.fidelity:
        report = json.loads(Path(args.fidelity).read_text())
        (FIXTURES / "vllm-fidelity.json").write_text(json.dumps(report, indent=1, sort_keys=True) + "\n")
        sums["vllm-fidelity.json"] = file_sha(FIXTURES / "vllm-fidelity.json")
        manifest["vllm_fidelity"] = {k: report[k] for k in ("vllm_version", "cases", "equal", "context_error_equal", "tokenizer")}
    (FIXTURES / "manifest.json").write_text(json.dumps(manifest, indent=1, sort_keys=True) + "\n")
    sums["manifest.json"] = file_sha(FIXTURES / "manifest.json")
    (FIXTURES / "SHA256SUMS").write_text("".join(f"{digest}  {name}\n" for name, digest in sorted(sums.items())))
    print(json.dumps({"files": sorted(sums), "openhands_last_turn": manifest["cases"]["openhands_last_turn"],
                      "case_turns_found": sorted(by_turn)}, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
