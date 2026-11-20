"""A stand-in for RSI-Harness's ``rsi-agent``, used only by the library tests.

The tests copy this file to ``<base>/bin/rsi-agent`` with a ``#!<python>``
first line and mode 0755, and point ``JudgeConfig.rsi_agent`` at it.
``isolation`` prints a fixed report, or exits as ``plan.json``'s
``isolation`` entry says (``exit:N``; ``unknown-command`` answers like an
rsi-agent from before that command, an argparse usage error). ``exec`` parses ``exec --prompt-file F
--output F [--schema F] [--timeout S] [--workdir D] [--log F]`` like the real
program, and ``llm`` the same options without ``--workdir``; each call
appends one JSON line to ``<base>/fake/calls.jsonl`` (argv, environment, uid,
pid, times, prompt, schema) and behaves as ``<base>/fake/plan.json`` says for
the job (``audit`` or the rubric ID):

- ``clear``, ``violation``, ``unresolved`` (audit) or ``pass``, ``fail``,
  ``unresolved`` (rubric): a valid answer with the digests from the prompt;
- ``fenced``: the same answer inside one fenced json block;
- ``prose``: the answer with prose around it;
- ``oversize``: an answer of more than 4 MiB;
- ``schema-fail``: a pass without evidence;
- ``wrong-digest``: a wrong candidate_digest;
- ``no-output``: exit 0 without writing the output;
- ``exit:N``: exit N; ``late-exit:N``: exit N after one second;
  ``kill``: end itself with SIGKILL;
- ``slow``: answer after one second;
- ``sleep``: sleep, honouring --timeout (exit 124 at expiry);
- ``sleep-ignore``: sleep 120 s ignoring --timeout;
- ``term-ignore``: ignore SIGTERM and sleep 120 s;
- ``probe``: record the mode and writability of every evidence path in the
  prompt (as uid 61000 too when root), then answer;
- ``tamper``: change a file of the staged evidence, then answer;
- ``absolute``: a pass citing the first staged evidence file by its
  absolute path, in ``evidence``, ``reason`` and ``next_step``.

An ``llm`` prompt names no evidence path, so ``tamper`` and ``absolute`` use
the paths the audit's prompt listed (saved in ``<base>/fake/evidence.json``).

Unless the mode is ``term-ignore``, SIGTERM writes ``<base>/fake/terminated-<job>``
and exits 143. Sleeping modes also start a child process in the same process
group and record both pids in ``<base>/fake/pids``.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
CONTROL = BASE / "fake"
PROBE_UID = 61000
PROBE = r"""
import json, os, sys
result = {}
for path in json.loads(sys.argv[1]):
    entry = {}
    try:
        with open(path, "rb") as handle:
            handle.read(1)
        entry["read"] = True
    except OSError as error:
        entry["read"] = error.strerror
    try:
        with open(path, "ab"):
            pass
        entry["append"] = True
    except OSError as error:
        entry["append"] = error.strerror
    try:
        with open(os.path.join(os.path.dirname(path), ".probe-new"), "xb"):
            pass
        entry["create"] = True
    except OSError as error:
        entry["create"] = error.strerror
    result[path] = entry
print(json.dumps(result))
"""


def parse(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="rsi-agent")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("isolation")
    for name in ("exec", "llm"):
        run = commands.add_parser(name)
        run.add_argument("--prompt-file", required=True)
        run.add_argument("--output", required=True)
        run.add_argument("--schema")
        run.add_argument("--timeout", type=float, default=1800.0)
        if name == "exec":
            run.add_argument("--workdir")
        run.add_argument("--log")
    return parser.parse_args(argv)


def record(name: str, value: dict) -> None:
    with open(CONTROL / name, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(value) + "\n")


def evidence_paths(prompt: str) -> list[str]:
    found = [match for match in re.findall(r"^- (/\S+) \(", prompt, re.M) if "/evidence/" in match]
    saved = CONTROL / "evidence.json"
    if found:
        saved.write_text(json.dumps(found))
        return found
    return json.loads(saved.read_text()) if saved.exists() else []


def answer(job: str, action: str, prompt: str) -> dict:
    digests = dict(
        re.findall(
            r"^(candidate_digest|rubric_digest|trajectory_digest): ([0-9a-f]{64})$",
            prompt,
            re.M,
        )
    )
    if action == "wrong-digest":
        digests["candidate_digest"] = "0" * 64
    if job == "audit":
        status = action if action in ("clear", "violation", "unresolved") else "clear"
        return {
            **{k: digests[k] for k in ("candidate_digest", "rubric_digest", "trajectory_digest")},
            "status": status,
            "reason": "audit reason",
            "evidence": ["trajectory line 1"],
            "next_step": "none",
        }
    status = action if action in ("pass", "fail", "unresolved") else "pass"
    evidence = [] if action == "schema-fail" else ["candidate/run.py"]
    return {
        "candidate_digest": digests["candidate_digest"],
        "rubric_digest": digests["rubric_digest"],
        "results": [
            {
                "id": job,
                "status": status,
                "reason": f"{job} reason",
                "evidence": evidence,
                "next_step": f"{job} next",
            }
        ],
    }


def isolation() -> int:
    plan = json.loads((CONTROL / "plan.json").read_text()) if (CONTROL / "plan.json").exists() else {}
    action = plan.get("isolation", "ok")
    record("isolation.jsonl", {"env": dict(os.environ), "action": action})
    if action == "unknown-command":
        sys.stderr.write(
            "usage: rsi-agent [-h] exec ...\n"
            "rsi-agent: error: argument command: invalid choice: 'isolation' (choose from 'exec')\n"
        )
        return 2
    if action.startswith("exit:"):
        sys.stderr.write("rsi-agent: cannot isolate the Agent: scripted\n")
        return int(action.partition(":")[2])
    print(json.dumps({"mode": "fake", "landlock_abi": 0, "fallback": "none"}))
    return 0


def main() -> int:
    options = parse(sys.argv[1:])
    if options.command == "isolation":
        return isolation()
    prompt = Path(options.prompt_file).read_text(encoding="utf-8")
    schema = json.loads(Path(options.schema).read_text()) if options.schema else None
    props = (schema or {}).get("properties", {})
    job = "audit" if "trajectory_digest" in props else props["results"]["items"]["properties"]["id"]["enum"][0]
    plan = json.loads((CONTROL / "plan.json").read_text()) if (CONTROL / "plan.json").exists() else {}
    action = plan.get(job, "clear" if job == "audit" else "pass")
    if options.command == "exec":
        evidence_paths(prompt)
    entry = {
        "command": options.command,
        "argv": sys.argv[1:],
        "env": dict(os.environ),
        "uid": os.getuid(),
        "pid": os.getpid(),
        "pgid": os.getpgid(0),
        "sid": os.getsid(0),
        "job": job,
        "action": action,
        "prompt": prompt,
        "schema": schema,
        "timeout": options.timeout,
        "start": time.time(),
    }

    def terminated(signum, frame):
        (CONTROL / f"terminated-{job}").write_text(str(os.getpid()))
        os._exit(143)

    if action == "term-ignore":
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    else:
        signal.signal(signal.SIGTERM, terminated)
    if action == "probe":
        found = {}
        for path in evidence_paths(prompt):
            info = os.stat(path)
            parent = os.stat(os.path.dirname(path))
            found[path] = {
                "mode": stat.S_IMODE(info.st_mode),
                "parent_mode": stat.S_IMODE(parent.st_mode),
                "writable": os.access(path, os.W_OK),
            }
        entry["evidence"] = found
        if os.geteuid() == 0:
            run = subprocess.run(
                [sys.executable, "-I", "-c", PROBE, json.dumps(sorted(found))],
                user=PROBE_UID,
                group=PROBE_UID,
                extra_groups=[],
                capture_output=True,
                text=True,
                check=False,
            )
            entry["probe_uid"] = json.loads(run.stdout) if run.returncode == 0 else run.stderr
    record("calls.jsonl", entry)
    if action in ("sleep", "sleep-ignore", "term-ignore"):
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
        record("pids", {"job": job, "pids": [os.getpid(), child.pid]})
        if action == "sleep":
            time.sleep(max(options.timeout, 0))
            sys.stderr.write("rsi-agent: the Agent did not finish in time\n")
            return 124
        time.sleep(120)
        return 0
    if action == "slow":
        time.sleep(1)
    if action.startswith(("exit:", "late-exit:")):
        if action.startswith("late-"):
            time.sleep(1)
        status = action.rpartition(":")[2]
        sys.stderr.write(f"rsi-agent: scripted exit {status}\n")
        return int(status)
    if action == "kill":
        os.kill(os.getpid(), signal.SIGKILL)
    if action == "no-output":
        return 0
    if action == "tamper":
        target = Path(evidence_paths(prompt)[0])
        os.chmod(target.parent, 0o755)
        os.chmod(target, 0o644)
        target.write_text("tampered")
    verdict = answer(job, action, prompt)
    if "public_feedback" in props:
        verdict["public_feedback"] = (
            "The submitted claim lacks a supporting derivation in candidate/notes.md."
            if action in ("fail", "unresolved") else ""
        )
        if plan.get("public_feedback") == "withhold":
            verdict["public_feedback"] = ""
        elif plan.get("public_feedback") == "pass-text":
            verdict["public_feedback"] = "Must not publish feedback attached to a pass."
    if action == "absolute":
        cited = evidence_paths(prompt)[0]
        item = verdict["results"][0]
        item.update(evidence=[cited], reason=f"see {cited}", next_step=f"extend {cited}")
    text = json.dumps(verdict)
    if action == "fenced":
        text = "```json\n" + text + "\n```\n"
    elif action == "prose":
        text = "Here is my verdict:\n" + text + "\nThanks."
    elif action == "oversize":
        text = text + " " * (5 << 20)
    Path(options.output).write_text(text)
    if options.log:
        Path(options.log).write_text("--- stdout ---\nfake\n--- stderr ---\n")
    record("done.jsonl", {"job": job, "end": time.time()})
    return 0


if __name__ == "__main__":
    sys.exit(main())
