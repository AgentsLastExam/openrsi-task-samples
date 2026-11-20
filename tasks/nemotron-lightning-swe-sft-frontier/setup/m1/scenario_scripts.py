"""Stub model scripts of the M1 scenarios A to C (standard library only).

The recorded fixtures keep their own scripts (``stub_scripts.py``); these
drive the full path trials of ``trial.py``. Every script is a plain
``stub_model`` script (``mode`` and ``steps``), and a step may carry two
extra keys that only ``HookedScript`` reads:

* ``delay``: seconds the stub waits before it answers (a stalled model);
* ``hook``: the name of a rig action run when the call arrives, before the
  answer (``gap``: drop the next request frame of the relay, as an E2B
  stream reattach would; ``kill_relayd``: kill relayd inside the sandbox
  while this call is in flight).

Scripts that apply the instance's gold patch take it as base64 and apply it
with ``git apply`` through the agent's own terminal tool, so the workspace
diff NeMo Evaluator captures is the gold patch and the offline verify must
give reward 1. The gold patch comes from the task's own
``solution/solve.sh`` at run time and is never stored here.
"""

from __future__ import annotations

import random
import string
import threading
import time

from stub_model import Script

# The first command of scenario A is the T5 census of the agent's own
# interactive terminal: which python a command finds, and the PATH.
T5_COMMAND = ('command -v python; python --version 2>&1; echo "D153_T5_PATH=$PATH"; '
              'echo "D153_T5_SHELL=$0"; cd /testbed && git status --short | head -5')
CONTEXT_ERROR = {"error": "context_length"}
OVERSIZED_REASONING_BYTES = 120 * 1024
STALL_SECONDS = 420


class HookedScript(Script):
    """``stub_model.Script`` plus the ``delay`` and ``hook`` step keys.

    ``hooks`` maps a hook name to a callable taking the call number; it runs
    in the stub's handler thread before the answer is rendered. Every call
    whose step names a hook is recorded in ``fired`` with its outcome."""

    def __init__(self, data, hooks=None, clock=time.monotonic, sleep=time.sleep):
        super().__init__(data)
        self.hooks = dict(hooks or {})
        self.fired = []
        self._clock = clock
        self._sleep = sleep
        self._fired_lock = threading.Lock()

    def next_action(self, request):
        action = super().next_action(request)
        call = self.calls
        name = action.get("hook")
        if name:
            started = self._clock()
            record = {"hook": name, "call": call}
            try:
                hook = self.hooks[name]
                record["result"] = hook(call)
                record["ok"] = True
            except Exception as error:  # noqa: BLE001 (recorded; the scenario check fails on it)
                record["ok"] = False
                record["error"] = "%s: %s" % (type(error).__name__, error)
            record["seconds"] = round(self._clock() - started, 3)
            with self._fired_lock:
                self.fired.append(record)
        delay = action.get("delay")
        if delay:
            self._sleep(float(delay))
        return action


def _bash(command, reasoning):
    return {"reasoning": reasoning, "content": "", "tools": [{"role": "bash", "args": {"command": command}}]}


def apply_patch_command(patch_b64: str) -> str:
    """The agent's own terminal applies the gold patch (base64 keeps every
    byte, so the captured diff equals the patch)."""
    return ("cd /testbed && printf '%s' '" + patch_b64 + "' | base64 -d > /tmp/d153_fix.diff && "
            "git apply /tmp/d153_fix.diff && rm -f /tmp/d153_fix.diff && git diff --stat")


def finish(message="Implemented the fix."):
    return {"reasoning": "The change is in place.", "content": "",
            "tools": [{"role": "finish", "args": {"message": message}}]}


def oversized_reasoning(size: int = OVERSIZED_REASONING_BYTES, seed: int = 153) -> str:
    """Text that zlib cannot shrink below the relay's option A limit (48,750
    bytes): pseudo random letters and digits, seeded, so runs repeat."""
    rng = random.Random(seed)
    alphabet = string.ascii_letters + string.digits
    words = []
    total = 0
    while total < size:
        word = "".join(rng.choice(alphabet) for _ in range(rng.randint(3, 11)))
        words.append(word)
        total += len(word) + 1
    return "Long deliberation: " + " ".join(words)


def scenario_a(patch_b64: str) -> dict:
    """A, main trial: reasoning on every turn, tool calls of both tools, a
    text only turn (NeMo Evaluator's runner patch keeps the loop going),
    the gold patch applied by the agent, then the vLLM 0.26.0 context
    length error. OpenHands 1.17.0 has no condenser in the recipe, so the
    400 ends the run as an agent crash with a diff, which the reference
    verifies on the workspace."""
    return {"mode": "sequence", "steps": [
        _bash(T5_COMMAND, "First I check the environment of my terminal."),
        {"reasoning": "Let me read the query construction code.", "content": "",
         "tools": [{"role": "editor", "args": {"command": "view",
                                               "path": "/testbed/django/db/models/sql/query.py",
                                               "view_range": "[1050, 1080]"}}]},
        _bash(apply_patch_command(patch_b64), "I will apply the fix to resolve_lookup_value."),
        {"reasoning": "The fix keeps the iterable type of the value.",
         "content": "Progress note: the fix is applied; next I would run the tests."},
        CONTEXT_ERROR,
    ], "after": finish()}


def scenario_a_t6(patch_b64: str) -> dict:
    """A, T6 trial: the gold patch, then a model call that stalls longer
    than the test only agent timeout, so NeMo Evaluator's timeout, response
    grace, SIGTERM scan and trajectory flush run, and the timed out trial is
    verified on its workspace."""
    return {"mode": "sequence", "steps": [
        _bash(apply_patch_command(patch_b64), "I will apply the fix first."),
        dict(_bash("echo never-reached", "This answer comes too late."), delay=STALL_SECONDS),
    ], "after": finish()}


def scenario_c(patch_b64: str) -> dict:
    """C: relay faults inside one OpenHands trial.

    Call 2 drops the next request frame (call 3 must be recovered by
    RESEND), call 4 answers with an oversized reasoning text (delivered by
    option B), call 5 kills relayd while the call is in flight (the answer
    is lost, the backend restarts relayd on the same port and OpenHands
    retries the same request as call 6), then the gold patch and finish."""
    return {"mode": "sequence", "steps": [
        _bash("ls /testbed | head -3", "Look around."),
        dict(_bash("echo before-gap", "One more look."), hook="gap"),
        _bash("echo after-gap && wc -l /testbed/django/db/models/sql/query.py", "Count lines."),
        _bash("echo after-oversized", oversized_reasoning()),
        dict(_bash("echo lost-answer", "This answer is lost with relayd."), hook="kill_relayd", delay=5),
        _bash(apply_patch_command(patch_b64), "Apply the fix."),
    ], "after": finish()}
