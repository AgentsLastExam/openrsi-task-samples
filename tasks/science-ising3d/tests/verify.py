"""The Task's entry: runs the science Judge (judge.py) and writes its result.

judge.py and science_judge.py call models only through an ``rsi-agent`` program and read the
agent's trajectory below a directory with a manifest. This stages both from what Orbit gives
a verifier, an ``rsi-agent`` that makes each call an Orbit Judge call (rsi_agent.py), runs
judge.py on the image's own python3, and turns its reward, a count of rubrics, into a share.
"""

import hashlib
import json
import os
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path

from orbit_verify import write

HERE = Path(__file__).resolve().parent
FEEDBACK_BYTES = 60 * 1024  # Orbit takes 64 KiB
# review-error.json codes for which the candidate is to blame: it earns nothing. Every other
# code is a Judge that could not judge, which is no score.
CANDIDATE_ERRORS = {"integrity_violation", "candidate_missing", "candidate_bounds"}


def stage_trajectory(root: Path) -> None:
    """The trajectory as science_judge reads it: files and a manifest of their digests."""
    root.mkdir()
    files = {}
    for name, variable in (
        ("agent_prompt.md", "ORBIT_TASK_INSTRUCTION_PATH"),
        ("trajectory.json", "ORBIT_TRAJECTORY_PATH"),
    ):
        source = os.environ.get(variable)
        if source and Path(source).is_file():
            files[name] = Path(source).read_bytes()
    entries = []
    for name, data in files.items():
        (root / name).write_bytes(data)
        entries.append(
            {
                "path": name,
                "source_size": len(data),
                "offset": 0,
                "bytes": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
                "truncated": False,
                "previous_size": None,
            }
        )
    manifest = {
        "schema_version": 1,
        "round_id": "agent",
        "previous_round_id": None,
        "limit_bytes": sum(len(data) for data in files.values()),
        "files": entries,
    }
    (root / "manifest.json").write_text(json.dumps(manifest))


def stage_agent(path: Path) -> None:
    """An executable ``rsi-agent``, which the Judge starts with PATH and LANG alone: it
    carries the variables Orbit gave this verifier, its Judge tokens and proxy among them."""
    exports = "".join(
        f"export {name}={shlex.quote(value)}\n"
        for name, value in sorted(os.environ.items())
        if name.startswith("ORBIT_") or name.lower() in {"http_proxy", "https_proxy", "no_proxy"}
    )
    path.write_text(
        f"#!/bin/sh\n{exports}"
        f"exec {shlex.quote(sys.executable)} -B {shlex.quote(str(HERE / 'rsi_agent.py'))} \"$@\"\n"
    )
    path.chmod(0o700)


def judge_models() -> dict[str, str]:
    """Names for the Judge's records, of the models the Run configures."""
    config = json.loads(Path(os.environ["ORBIT_VERIFY_CONFIG_PATH"]).read_text())
    llm, agent = config["llm"], config["agent"]
    return {
        "RSI_JUDGE_MODEL": llm["model"],
        "RSI_JUDGE_MODEL_EFFORT": llm["reasoning_effort"],
        "RSI_AGENT_NAME": agent["adapter"],
        "RSI_AGENT_MODEL": agent["model"],
        "RSI_AGENT_REASONING_EFFORT": agent["reasoning_effort"],
        "RSI_JUDGE_NETNS": "private",
        "RSI_JUDGE_ISOLATION_FALLBACK": "none",
    }


def main() -> int:
    root = Path(tempfile.mkdtemp(prefix="science-", dir="/var/tmp"))
    root.chmod(0o711)  # the routes' own accounts reach their copies below it
    logs = root / "logs"
    stage_trajectory(root / "agent")
    stage_agent(root / "rsi-agent")
    env = {key: value for key, value in os.environ.items() if not key.startswith("ORBIT_")}
    env |= judge_models()
    env |= {
        "SCIENCE_LOGS_DIR": str(logs),
        "SCIENCE_TRAJECTORY_DIR": str(root / "agent"),
        "SCIENCE_RSI_AGENT": str(root / "rsi-agent"),
    }
    process = subprocess.Popen(
        ["python3", "-I", "-B", str(HERE / "judge.py")],
        env=env,
        cwd="/",
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        text=True,
        errors="replace",
    )
    lines = []
    for line in process.stdout:
        print(line, end="", flush=True)
        lines.append(line)
    code = process.wait()
    feedback = "".join(lines).encode()[-FEEDBACK_BYTES:].decode(errors="ignore")

    rubrics = len(json.loads((HERE / "rubrics.json").read_text())["rubrics"])
    if code == 0:
        passed = json.loads((logs / "reward.json").read_text())["reward"]
        review = json.loads((logs / "review.json").read_text())
    else:
        review = json.loads((logs / "review-error.json").read_text())
        if review.get("code") not in CANDIDATE_ERRORS:
            print(f"the Judge could not judge: {json.dumps(review)}", file=sys.stderr)
            return 1
        passed = 0
    write(
        {"reward": passed / rubrics, "passed": passed, "rubrics": rubrics, "review": review},
        feedback=feedback,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
