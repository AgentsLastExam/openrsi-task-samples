"""Scripts of the stub model for the M1 recordings (standard library only).

``openhands_script`` drives OpenHands SDK 1.17.0 past the 200 iteration cap
of the recipe: tool calls with reasoning on most turns, text only turns
(NEL's runner patch keeps the loop going), one HTTP 500 that LiteLLM
retries (so the proxy sees more requests than iterations and the
turn_counter reaches turn 201), a file view and one small edit so the
stateless verify has a patch to carry. The agent never calls ``finish``.

``terminus_script`` drives Terminus 2 (Harbor 0.3.0, json parser) through
a few episodes, a 400 context error from the vLLM 0.26.0 server that
triggers NEL's context length matcher and Terminus' summarization (summary,
questions, answers subagents, answered by the stub's terminus mode), then
a few more episodes and the double ``task_complete``. No keystroke solves
the task: the recording is not a solution.
"""

from __future__ import annotations

import json

OPENHANDS_TURNS = 205
OPENHANDS_TEXT_ONLY = (12, 101)
OPENHANDS_ERROR_AT = 57


def openhands_script(turns: int = OPENHANDS_TURNS) -> dict:
    steps = []
    for n in range(1, turns + 1):
        if n == OPENHANDS_ERROR_AT:
            steps.append({"error": "internal"})
            continue
        if n in OPENHANDS_TEXT_ONLY:
            steps.append({
                "reasoning": f"Turn {n}: summarizing what I have seen so far before the next command.",
                "content": f"Progress note {n}: the repository is a Django checkout; continuing the inspection.",
            })
            continue
        if n == 3:
            tool = {"role": "editor", "args": {"command": "view", "path": "/testbed/django/db/models/sql/query.py", "view_range": "[1050, 1080]"}}
        elif n == 5:
            tool = {"role": "bash", "args": {"command": "cd /testbed && printf '# d153 rig marker\\n' >> django/db/models/sql/query.py && git diff --stat"}}
        elif n % 7 == 0:
            tool = {"role": "bash", "args": {"command": f"cd /testbed && git log --oneline -{1 + n % 5} && echo turn-{n}"}}
        elif n % 3 == 0:
            tool = {"role": "bash", "args": {"command": f"ls /testbed/django/db/models | head -{2 + n % 9} && echo turn-{n}"}}
        else:
            tool = {"role": "bash", "args": {"command": f"echo turn-{n} && wc -l /testbed/django/db/models/sql/query.py"}}
        steps.append({
            "reasoning": f"Turn {n}: I will run one more inspection command to learn about the codebase.",
            "content": "",
            "tools": [tool],
        })
    return {"mode": "sequence", "steps": steps}


def _terminus(analysis: str, plan: str, keystrokes: list[str], complete: bool = False) -> dict:
    body = {
        "analysis": analysis,
        "plan": plan,
        "commands": [{"keystrokes": k, "duration": 0.5} for k in keystrokes],
        "task_complete": complete,
    }
    return {"reasoning": f"Thinking about: {plan}", "content": json.dumps(body, indent=2)}


TERMINUS_EARLY_ERROR_AT = 6
TERMINUS_LATE_ERROR_AT = 22


def terminus_script() -> dict:
    """Two 400 context errors. NEL's unwind patch removes at least 10
    message pairs (``solvers/harbor.py:1596-1625``): after the early one
    nothing is left, so Terminus restarts from the instruction without
    subagents (``terminus_2.py:778-779``); after the late one (15 more
    episodes) messages remain and the three summarization subagents run."""
    steps = [
        _terminus("Fresh terminal in /app.", "List the working directory.", ["ls -la /app\n"]),
        _terminus("The directory is empty.", "Check the operating system.", ["head -3 /etc/os-release\n"]),
        _terminus("Ubuntu userland.", "Write a scratch file.", ["echo draft > /tmp/draft.txt\n"]),
        _terminus("Scratch file written.", "Inspect it.", ["cat /tmp/draft.txt; ls /tmp\n"]),
        _terminus("Looks fine.", "Print the year for the log.", ["date -u +%Y\n"]),
        {"error": "context_length"},
    ]
    for n in range(7, TERMINUS_LATE_ERROR_AT):
        steps.append(_terminus(f"Episode {n}.", f"Inspect step {n}.", [f"echo episode-{n}; ls /app | wc -l\n"]))
    steps.append({"error": "context_length"})
    steps += [
        _terminus("Continuing after the handoff.", "List /app again.", ["ls -la /app\n"]),
        _terminus("Still empty.", "Write a placeholder pattern.", ["printf '%s\\n' 'placeholder' > /tmp/pattern.txt\n"]),
        _terminus("Placeholder written.", "Stop here.", [], True),
    ]
    after = _terminus("Confirming.", "Mark complete.", [], True)
    return {"mode": "terminus", "steps": steps, "after": after}
