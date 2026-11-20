"""Runner of the Judge's Terminal-Bench 2.1 phase (V3_PLAN.md, Judge design;
WP-v3-5), in the Harbor 0.23.0 venv of the image (``/opt/venvs/aes``).

``tests/tb21.py`` writes the plan and starts this file as

    <harbor python> -I -B /tests/tbrun.py <plan.json>

with the broker endpoint the harness bound (``RSI_SANDBOX_*``), a private
``HOME`` and the fixed values of ``tb21.run_runner``. It never prints to the
Judge's stdout (its output goes to a private log) and writes:

* ``results.jsonl``: one row per planned trial, appended as each ends (its
  outcome, reward, the Harbor exception of its last try, the exception types
  of the tries before, the Pi agent's own token counts, and the paths of the
  last try's session log and verifier output);
* ``runner.json``: the pin check, the counts and the timing.

Before any trial it checks the pins of ``tests/assets/tb21-pins.json``:
Harbor is 0.23.0 and its package files equal the pinned wheel's
(``files_sha256`` over ``path<TAB>sha256`` lines), the AutoEnvScaling files
of the agent path (``PiAgent`` and the ``agent_config`` it is built with)
equal ``720d5d9``'s (agent phases), and the environment package imported is
the Judge's copy (``tests/tbenv/d153rl``) with its pinned files. A failed
check writes ``runner.json`` with ``pins: failed`` and runs nothing.

The agent is AutoEnvScaling's ``PiAgent``, configured by AutoEnvScaling's own
``evals.terminal_bench.agent_config`` (the endpoint of the plan, the task's
own agent timeout, a 1200 s setup timeout, the API key from the runner's
environment) with the try's relay URL as ``base_url``; the d153 environment
unpacks the image's Pi runtime layer before ``PiAgent.setup``, so its
install script finds Node.js and Pi at the pinned versions and installs
nothing (Work's agent path; Harbor's built in ``pi`` agent would install Pi
over the network). Every trial runs at the phase shape (Harbor's
``override_cpus``, ``override_memory_mb`` and ``override_storage_mb``, as
AutoEnvScaling's evaluation does on Daytona). A gate phase runs Harbor's
oracle agent.

Trials start in the plan's order (longest cap first) on ``concurrency``
workers; a worker runs one trial to its end, its retries included. A try
that Harbor ends with an infrastructure error outside the model's own
outcomes is tried again after a backoff, at most ``max_retries`` times, and
only while a new try still ends before the deadline at the task's caps;
every try has its own session id (the plan's ``sessions``), so its model
calls are counted apart. At the deadline every running try is cancelled
(the environment destroys its sandbox) and every trial not yet ended gets
the outcome ``deadline``; the runner then exits 0. Harbor's own cleanup of
a cancelled trial (log download, artifacts, the sandbox's stop) has no time
bound, so the runner bounds it: ``cancel_grace_sec`` (60 s) after the
deadline it writes the ``deadline`` row of every trial still in its
cleanup, writes ``runner.json`` and leaves at once (``os._exit``); a
sandbox it leaves behind ends at its lifetime. That is before the Judge's
own stop (120 s past the deadline), so the rows are whole.

The environment copy reaches ``d153nel`` and ``bootstrap.json`` through
``modelrelay.tools_dir()``; the runner points that function at a private
directory that links the Judge's ``d153nel`` and holds a ``bootstrap.json``
with only the pin of the bundled CPython 3.11 (``tb21-pins.json``
``sandbox_python``), which relayd needs in an image without
``/opt/miniconda3/bin/python3.11``.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import math
import os
import sys
import time
import traceback
from pathlib import Path
from typing import Any, Awaitable, Callable

LOG = logging.getLogger("d153.tbrun")
ORACLE = "oracle"


def classify(reward: float | None, exception: str | None, model_outcome: frozenset) -> str:
    """AutoEnvScaling's ``evals/scoring.py`` classification (``tb21.classify``)."""
    if exception is None:
        return "scored" if reward is not None else "verifier_broken"
    if exception in model_outcome and reward is not None:
        return "scored"
    return "infra_error"


def tree_lines(root: Path) -> tuple[str, int]:
    """sha256 over ``path<TAB>sha256`` lines of every file below ``root``
    (no ``__pycache__``, no bytecode), sorted by path, and the file count."""
    rows = []
    for path in sorted(Path(root).rglob("*")):
        rel = path.relative_to(root)
        if path.is_file() and "__pycache__" not in rel.parts and path.suffix not in (".pyc", ".pyo"):
            rows.append(f"{rel.as_posix()}\t{hashlib.sha256(path.read_bytes()).hexdigest()}\n")
    return hashlib.sha256("".join(sorted(rows)).encode()).hexdigest(), len(rows)


def record_lines(record: str, package: str = "harbor") -> tuple[str, int]:
    """The same digest from a wheel's ``RECORD`` text (its urlsafe base64
    sha256 values), over the files below ``package/``."""
    rows = []
    for line in record.splitlines():
        parts = line.rsplit(",", 2)
        if len(parts) != 3 or not parts[0].startswith(package + "/") or not parts[1].startswith("sha256="):
            continue
        raw = parts[1][len("sha256="):]
        digest = base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)).hex()
        rows.append(f"{parts[0][len(package) + 1:]}\t{digest}\n")
    return hashlib.sha256("".join(sorted(rows)).encode()).hexdigest(), len(rows)


def check_pins(plan: dict, pins: dict) -> list[str]:
    """Problems of the pinned Harbor, AutoEnvScaling files and environment copy."""
    import importlib.metadata
    import importlib.util

    problems = []
    harbor_pin = pins["harbor"]
    try:
        version = importlib.metadata.version("harbor")
    except importlib.metadata.PackageNotFoundError:
        return ["harbor is not installed"]
    if version != harbor_pin["version"]:
        problems.append(f"harbor {version}, pinned {harbor_pin['version']}")
    spec = importlib.util.find_spec("harbor")
    if spec is None or not spec.submodule_search_locations:
        return problems + ["harbor is not a package"]
    digest, count = tree_lines(Path(list(spec.submodule_search_locations)[0]))
    if digest != harbor_pin["files_sha256"] or count != harbor_pin["files"]:
        problems.append(f"harbor package files {digest[:12]} ({count}), pinned {harbor_pin['files_sha256'][:12]} "
                        f"({harbor_pin['files']})")
    env_root = Path(plan["env_root"])
    for name, want in pins["environment"]["files"].items():
        path = env_root / "d153rl" / name
        got = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None
        if got != want:
            problems.append(f"environment copy {name} differs from its pin")
    if plan.get("agent"):
        root = importlib.util.find_spec("autoenvscaling")
        if root is None or not root.submodule_search_locations:
            return problems + ["autoenvscaling is not importable"]
        base = Path(list(root.submodule_search_locations)[0]).parent
        for rel, want in pins["autoenvscaling"]["files"].items():
            path = base / rel
            got = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None
            if got != want:
                problems.append(f"{rel} differs from its pin")
    return problems


def private_tools(plan: dict, pins: dict, root: Path) -> Path:
    """The directory ``modelrelay.tools_dir()`` returns in this process."""
    tools = root / "tools"
    tools.mkdir(parents=True, exist_ok=True)
    link = tools / "d153nel"
    if not link.exists():
        link.symlink_to(Path(plan["tools_root"]) / "d153nel")
    (tools / "bootstrap.json").write_text(json.dumps({"sandbox_python": pins["sandbox_python"]}) + "\n")
    return tools


TrialFactory = Callable[["Runner", dict, str, dict], Awaitable[dict]]


class Runner:
    def __init__(self, plan: dict, *, clock: Callable[[], float] = time.time,
                 trial_factory: TrialFactory | None = None, sleep: Callable[[float], Awaitable[Any]] | None = None,
                 on_abandon: Callable[[dict], Any] | None = None) -> None:
        self.plan = plan
        self.clock = clock
        self.sleep = sleep or asyncio.sleep
        self.deadline = float(plan["deadline"])
        self.no_retry = frozenset(plan["no_retry"])
        self.model_outcome = frozenset(plan["model_outcome"])
        self.results = Path(plan["results"])
        self.trials_dir = Path(plan["trials_dir"])
        self.trial_factory = trial_factory
        self.counts = {"scored": 0, "infra_error": 0, "verifier_broken": 0, "deadline": 0, "retries": 0,
                       "abandoned": 0}
        self.cancel_grace = float(plan.get("cancel_grace_sec", 60.0))
        self.on_abandon = on_abandon
        self.active: dict[str, dict] = {}      # trial name: its progress (the trial, start, tries so far)
        self.written: set[str] = set()
        self._lock = asyncio.Lock()

    # Harbor configuration.

    def environment(self, trial: dict, sid: str) -> dict:
        """The d153 environment's settings of one try (its own session id)."""
        environment = dict(trial["environment"])
        if "relay_sid" in environment:
            environment["relay_sid"] = sid
        return environment

    def agent_config(self, environment: dict) -> Any:
        from harbor.models.trial.config import AgentConfig

        agent = self.plan.get("agent")
        if not agent:
            return AgentConfig(name=ORACLE)
        import d153rl.harbor_env as harbor_env  # pyright: ignore[reportMissingImports] (the Judge's copy)
        from autoenvscaling.evals.endpoint import EndpointSpec
        from autoenvscaling.evals.terminal_bench import EvalSettings, agent_config

        endpoint = agent["endpoint"]
        base_url = harbor_env.pi_base_url(harbor_env.EnvSettings.load(spec=environment, environ={}))
        spec = EndpointSpec(model=agent["model_name"], api_key_env=agent["api_key_env"], api=endpoint["api"],
                            context_window=endpoint["context_window"],
                            max_output_tokens=endpoint["max_output_tokens"], sampling=dict(endpoint["sampling"]))
        settings = EvalSettings(endpoint=spec, tools=endpoint["tools"], agent_timeout_sec=None)
        config = agent_config(settings, import_path=agent["import_path"], extra_kwargs={"base_url": base_url})
        if config.override_setup_timeout_sec != agent["setup_timeout_sec"]:
            raise RuntimeError("AutoEnvScaling's agent_config no longer sets the pinned setup timeout")
        return config

    def trial_config(self, trial: dict, attempt_name: str, environment: dict) -> Any:
        from harbor.models.trial.config import EnvironmentConfig, TaskConfig, TrialConfig

        shape = self.plan["shape"]
        multiplier = float(self.plan["setup_timeout_sec"]) / float(trial["build_sec"])
        return TrialConfig(
            task=TaskConfig(path=Path(trial["task_dir"])), trials_dir=self.trials_dir, trial_name=attempt_name,
            agent=self.agent_config(environment),
            environment=EnvironmentConfig(import_path=self.plan["env_import"], delete=True,
                                          override_cpus=shape["cpus"], override_memory_mb=shape["memory_mb"],
                                          override_storage_mb=shape["disk_mb"], kwargs={"d153": environment}),
            environment_build_timeout_multiplier=multiplier)

    async def one_try(self, trial: dict, attempt_name: str, environment: dict) -> dict:
        """One Harbor trial: ``{reward, exception, output_tokens, input_tokens}``."""
        if self.trial_factory is not None:
            return await self.trial_factory(self, trial, attempt_name, environment)
        from harbor.trial.trial import Trial

        try:
            config = self.trial_config(trial, attempt_name, environment)
            harbor_trial = await Trial.create(config)
            result = await harbor_trial.run()
        except asyncio.CancelledError:
            raise
        except Exception as error:  # noqa: BLE001 (a try that Harbor could not even record)
            LOG.error("trial %s raised: %s", attempt_name, "".join(traceback.format_exception(error))[-4000:])
            return {"reward": None, "exception": type(error).__name__}
        verifier = result.verifier_result
        rewards = (verifier.rewards if verifier is not None else None) or {}
        reward = rewards.get("reward")
        if isinstance(reward, bool) or not isinstance(reward, (int, float)) or not math.isfinite(reward):
            reward = None
        info = result.exception_info
        agent = result.agent_result
        return {"reward": None if reward is None else float(reward),
                "exception": info.exception_type if info is not None else None,
                "output_tokens": getattr(agent, "n_output_tokens", None) if agent is not None else None,
                "input_tokens": getattr(agent, "n_input_tokens", None) if agent is not None else None}

    # The queue.

    def retry_fits(self, trial: dict) -> bool:
        """``tb21.retry_fits``: the longest backoff, the planning start and the caps before the deadline."""
        cap = float(trial["agent_sec"]) + float(trial["verifier_sec"])
        return self.clock() + float(self.plan["retry_wait"][1]) + float(self.plan["start_planning_sec"]) + cap \
            <= self.deadline

    async def run_trial(self, trial: dict) -> dict:
        started = self.clock()
        tries: list[str] = []
        outcome, last = "deadline", {"reward": None, "exception": None}
        sids = list(trial["sessions"])
        attempt_name = f"{trial['name']}__t1"
        progress = {"trial": trial, "started": started, "tries": tries, "attempt_name": attempt_name}
        self.active[trial["name"]] = progress
        retries = 0
        try:
            while True:
                index = len(tries)
                attempt_name = progress["attempt_name"] = f"{trial['name']}__t{index + 1}"
                remaining = self.deadline - self.clock()
                if remaining <= 0:
                    outcome, last = "deadline", {"reward": None, "exception": "DeadlineReached"}
                    break
                environment = self.environment(trial, sids[index])
                try:
                    last = await asyncio.wait_for(self.one_try(trial, attempt_name, environment), timeout=remaining)
                except asyncio.TimeoutError:
                    outcome, last = "deadline", {"reward": None, "exception": "DeadlineReached"}
                    break
                status = classify(last.get("reward"), last.get("exception"), self.model_outcome)
                outcome = status
                if status == "infra_error" and last.get("exception") not in self.no_retry \
                        and index < int(self.plan["max_retries"]) and index + 1 < len(sids) and self.retry_fits(trial):
                    tries.append(str(last.get("exception")))
                    retries += 1
                    first, longest = (float(v) for v in self.plan["retry_wait"])
                    await self.sleep(min(longest, first * 2 ** (retries - 1)))
                    continue
                break
            row = self.row(trial, outcome, last, tries, started, attempt_name)
            if await self.write(row):
                self.counts[outcome] = self.counts.get(outcome, 0) + 1
                self.counts["retries"] += retries
            return row
        finally:
            self.active.pop(trial["name"], None)

    def row(self, trial: dict, outcome: str, last: dict, tries: list[str], started: float, attempt_name: str) -> dict:
        trial_dir = self.trials_dir / attempt_name
        transcript = trial_dir / "agent" / "pi_transcript.jsonl"
        verifier = trial_dir / "verifier" / "test-stdout.txt"
        return {"name": trial["name"], "task": trial["task"], "attempt": trial["attempt"], "variant": trial["variant"],
                "outcome": outcome, "reward": last.get("reward") if outcome == "scored" else None,
                "exception": last.get("exception"), "retries": len(tries), "tries": list(tries),
                "output_tokens": last.get("output_tokens"), "input_tokens": last.get("input_tokens"),
                "seconds": round(self.clock() - started, 3), "trial_dir": str(trial_dir),
                "transcript": str(transcript) if transcript.is_file() else None,
                "verifier_stdout": str(verifier) if verifier.is_file() else None}

    async def write(self, row: dict) -> bool:
        """Append ``row`` unless its trial already has one (a trial abandoned at the deadline); True when written."""
        async with self._lock:
            if row["name"] in self.written:
                return False
            self.written.add(row["name"])
            with open(self.results, "a", encoding="utf-8") as stream:
                stream.write(json.dumps(row, sort_keys=True) + "\n")
                stream.flush()
            return True

    async def abandon(self) -> int:
        """The ``deadline`` row of every trial still running (its cancellation not ended)."""
        count = 0
        for progress in list(self.active.values()):
            trial = progress["trial"]
            row = self.row(trial, "deadline", {"reward": None, "exception": "DeadlineReached"}, progress["tries"],
                           progress["started"], progress["attempt_name"])
            if await self.write(row):
                count += 1
                self.counts["deadline"] += 1
                self.counts["retries"] += len(progress["tries"])
        self.counts["abandoned"] += count
        return count

    async def run(self) -> dict:
        queue: asyncio.Queue = asyncio.Queue()
        for trial in self.plan["trials"]:
            queue.put_nowait(trial)
        self.results.parent.mkdir(parents=True, exist_ok=True)
        self.trials_dir.mkdir(parents=True, exist_ok=True)

        async def worker() -> None:
            while True:
                try:
                    trial = queue.get_nowait()
                except asyncio.QueueEmpty:
                    return
                try:
                    await self.run_trial(trial)
                finally:
                    queue.task_done()

        count = max(1, min(int(self.plan["concurrency"]), len(self.plan["trials"])))
        workers = [asyncio.ensure_future(worker()) for _ in range(count)]
        bound = max(0.0, self.deadline - self.clock()) + self.cancel_grace
        _, pending = await asyncio.wait(workers, timeout=bound)
        if pending:
            # Harbor's cleanup of cancelled trials outlived the grace: their rows now, then leave.
            await self.abandon()
            for task in pending:
                task.cancel()
            if self.on_abandon is not None:
                self.on_abandon(dict(self.counts))
        return dict(self.counts)


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 1:
        print("usage: tbrun.py <plan.json>", file=sys.stderr)
        return 2
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    plan = json.loads(Path(args[0]).read_text(encoding="utf-8"))
    summary_path = Path(plan["summary"])
    summary: dict[str, Any] = {"format": 1, "started": time.time(), "trials": len(plan["trials"])}
    pins = json.loads(Path(plan["pins"]).read_text(encoding="utf-8"))
    env_root = Path(plan["env_root"]).resolve()
    sys.path.insert(0, str(env_root))
    problems = check_pins(plan, pins)
    if not problems:
        import d153rl.harbor_env as harbor_env  # pyright: ignore[reportMissingImports] (the Judge's copy)
        import d153rl.modelrelay as modelrelay  # pyright: ignore[reportMissingImports]

        where = getattr(harbor_env, "__file__", None)
        if where is None or not Path(where).resolve().is_relative_to(env_root):
            problems.append("the environment imported is not the Judge's copy")
        tools = private_tools(plan, pins, summary_path.parent)
        modelrelay.tools_dir = lambda: tools
    summary["pins"] = "failed" if problems else "ok"
    summary["pin_problems"] = problems
    if problems:
        summary_path.write_text(json.dumps(summary, indent=1, sort_keys=True) + "\n")
        LOG.error("pin check failed: %s", problems)
        return 0
    def finish(counts: dict) -> None:
        summary["counts"] = counts
        summary["finished"] = time.time()
        summary["deadline_reached"] = time.time() >= float(plan["deadline"])
        summary_path.write_text(json.dumps(summary, indent=1, sort_keys=True) + "\n")

    def leave(counts: dict) -> None:
        # Trials still in Harbor's cleanup past the grace: the rows are written, the summary now, and
        # the process leaves without waiting for them (asyncio.run would).
        summary["abandoned"] = True
        finish(counts)
        logging.shutdown()
        os._exit(0)

    runner = Runner(plan, on_abandon=leave)
    finish(asyncio.run(runner.run()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
