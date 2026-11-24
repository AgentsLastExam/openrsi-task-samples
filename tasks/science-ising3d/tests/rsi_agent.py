"""``rsi-agent`` for science_judge.py: each of its model calls as an Orbit Judge call.

``exec`` (the integrity audit, which reads files) is an Agent Judge and ``llm`` (a rubric
review, one plain call) an LLM Judge, with the models the Run configures.
"""

import argparse
import json
import signal
import sys
from pathlib import Path

from orbit_verify import JudgeError, judge


def expired(*_: object) -> None:
    sys.exit(124)


def main() -> int:
    parser = argparse.ArgumentParser(prog="rsi-agent")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("isolation")
    for name in ("exec", "llm"):
        command = commands.add_parser(name)
        command.add_argument("--prompt-file", type=Path, required=True)
        command.add_argument("--output", type=Path, required=True)
        command.add_argument("--schema", type=Path)
        command.add_argument("--timeout", type=int, default=1800)
        command.add_argument("--log", type=Path)
    args = parser.parse_args()
    if args.command == "isolation":
        # The calls run in the framework's identity and reach only the Gateway.
        print(json.dumps({"mode": "orbit", "landlock_abi": 0, "fallback": "none"}))
        return 0

    signal.signal(signal.SIGALRM, expired)
    signal.alarm(args.timeout)
    prompt = args.prompt_file.read_text(encoding="utf-8")
    schema = json.loads(args.schema.read_text()) if args.schema else None
    try:
        if args.command == "exec":
            answer = judge("agent", "integrity_audit", prompt=prompt, output_schema=schema)
        else:
            answer = judge("llm", args.prompt_file.parent.name, prompt=prompt, output_schema=schema)
    except JudgeError as error:
        print(error, file=sys.stderr)
        return 1
    staged = args.output.with_name(args.output.name + ".part")
    staged.write_text(json.dumps(answer), encoding="utf-8")
    staged.replace(args.output)
    return 0


if __name__ == "__main__":
    sys.exit(main())
