"""Benchmark proposal and metric checks used by the independent Science validator."""
from __future__ import annotations

import hashlib
import importlib.util
from pathlib import Path
from typing import Any

_SPEC = importlib.util.spec_from_file_location("benchmark_proposal_metadata",
    Path(__file__).resolve().parents[2] / "task-intake/scripts/proposal_metadata.py")
_metadata = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_metadata)


def validate(root: Path, config: dict, source_proposal: Path | None, *,
             shell_commands: Any) -> tuple[dict, list[dict]]:
    findings: list[dict] = []
    report = {"profile": "benchmark", "science_track": "benchmark",
              "proposal_sha256": None, "score_direction": None}

    def error(code: str, path: str, message: str) -> None:
        findings.append({"code": code, "path": path, "message": message})

    path = root / "tests/proposal.md"
    direction = None
    try:
        data = path.read_bytes()
        report["proposal_sha256"] = hashlib.sha256(data).hexdigest()
        parsed = _metadata.validate_benchmark_proposal(data.decode("utf-8"))
        direction = report["score_direction"] = parsed["score_direction"]
        if source_proposal is not None and source_proposal.read_bytes() != data:
            error("BENCHMARK_SOURCE_PROPOSAL", "tests/proposal.md", "proposal differs from approved source")
    except (OSError, ValueError) as exc:
        error("BENCHMARK_PROPOSAL", "tests/proposal.md", f"cannot validate approved proposal: {exc}")

    def block(parent: dict, key: str) -> dict:
        value = parent.get(key)
        return value if isinstance(value, dict) else {}

    metadata = block(config, "metadata")
    if metadata.get("science_track") != "benchmark":
        error("BENCHMARK_TRACK", "task.toml", 'set [metadata] science_track = "benchmark"')
    judge = block(block(metadata, "rsi_harness"), "verifier")
    # General already rejects model-access / explicit Science visibility fields.
    if judge.get("clean_image", True) is not True:
        error("BENCHMARK_JUDGE", "task.toml", "Benchmark requires a clean-image hidden General Judge")
    # Keep completed legacy tasks intact, but do not silently mix their scoring with this profile.
    for name in ("rubrics.json", "science_judge.py", "science-contract.yaml"):
        if (root / "tests" / name).exists():
            error("BENCHMARK_RUBRIC_RUNTIME", f"tests/{name}", "metric Benchmark uses the General evaluator, not the Science rubric runtime")
    if (root / "environment/science-public").exists():
        error("BENCHMARK_PRIVATE_LAYOUT", "environment/science-public", "do not export private evaluator assets to Work")
    try:
        readme = (root / "README.md").read_text()
    except OSError:
        readme = ""  # General reports a missing README.
    for argv in shell_commands(readme):
        for i, token in enumerate(argv):
            if token == "--score-direction":
                value = argv[i + 1] if i + 1 < len(argv) else ""
            elif token.startswith("--score-direction="):
                value = token.split("=", 1)[1]
            else:
                continue
            if value != direction:
                error("BENCHMARK_SCORE_DIRECTION", "README.md", "run/compile score direction must match the approved metric")
    return report, findings
