"""The Terminal-Bench 2.1 phase of a Judge round (V3_PLAN.md, "Judge design:
Terminal-Bench 2.1"; WP-v3-5).

A round runs its SWE-bench Verified shards first (``shards.py``, NeMo
Evaluator, unchanged) and then this phase: every planned (task, attempt) is
one Harbor 0.23.0 trial of AutoEnvScaling's ``PiAgent`` (Pi 0.80.6, the bash
tool only, no skills, compaction off), built with AutoEnvScaling's own
``evals.terminal_bench.agent_config``, in one Daytona sandbox of the d153
broker backed Harbor environment (``tests/tbenv/d153rl``, byte equal to
Work's ``environment/tools/rl/d153rl``, WP-v3-3), against the round's vLLM
server. This is the agent path of Work: the Pi runtime layer (Node.js and Pi
as pinned files in the image) is unpacked in the trial's sandbox before
``PiAgent.setup``, whose install script then finds the pinned versions and
installs nothing over the network; Harbor's own built in ``pi`` agent, which
installs Pi over the network at setup, is not used.

This module is the Judge's side, standard library only, in the Judge's own
interpreter:

* Tasks. The 89 tasks of the vendored tar, staged byte for byte except two
  things: the ``docker_image`` line of each ``task.toml`` becomes the pinned
  digest of ``images.json`` (``ref``; the task's tag is never pulled), and in
  the ``empty`` gate variant ``solution/solve.sh`` changes nothing. Each
  trial gets its image's pinned ``Env`` and ``WorkingDir`` on every exec (the
  environment's ``image_env`` and ``image_workdir``) and the phase shape (4
  vCPU, 8192 MiB, 10240 MiB, as AutoEnvScaling's evaluation overrides every
  trial on Daytona).
* Schedule. ``schedule`` orders the trials longest cap first (agent plus
  verifier timeout of the task, then task name, then attempt); the runner
  starts them in that order, ``CONCURRENCY`` (75) at once, which the round
  timeout table of ``task.toml`` needs (``phase_bounds`` reproduces it).
* Retries. A try that Harbor ends with an exception outside the model's
  own outcomes (``NO_RETRY_EXCEPTIONS``, AutoEnvScaling's list) is an
  infrastructure error; it is tried again, at most ``MAX_RETRIES`` (2) times,
  and only while the round deadline still fits a whole new try at the task's
  caps (``retry_fits``). Classification follows AutoEnvScaling's
  ``evals/scoring.py`` (``classify``).
* Model calls and tokens. Every try has its own session id (``sessions``);
  the relay of its sandbox runs in ``session`` mode, so Pi's base URL is
  ``http://127.0.0.1:<port>/s/<sid>`` and every call reaches the phase's
  token proxy (``tbproxy.py``) as ``/s/<sid>/v1/chat/completions``. The
  proxy stamps the engine ledger key, so the ledger gives each try's sampled
  tokens; a trial's tokens are the sum over its tries. The proxy also keeps
  the evidence of the deny rule: each request's new messages and each
  answer, per session, in the Judge's scratch (``evidence/<sid>.jsonl``),
  where nothing in the sandbox can reach it.
* Runner. ``tbrun.py`` runs the trials in the Judge's Harbor 0.23.0 venv
  (``/opt/venvs/aes``), after it checks the Harbor package, the
  AutoEnvScaling agent files and the environment copy against
  ``assets/tb21-pins.json``. It writes one result row per planned trial;
  this module turns the rows into the evaluator's trial records. At the
  deadline the runner cancels its trials and leaves within
  ``CANCEL_GRACE_SEC``; a runner the Judge still has to stop is scored
  from the rows it wrote.
* Deny list. ``assets/tb21-deny.json`` (pinned here by ``DENY_SHA256``):
  the benchmark's whole hosts, which every trial's ``/etc/hosts`` blocks
  best effort (Daytona has no deny rule), the denied paths on shared hosts
  and their known mirrors (GitHub organizations, also below a mirror's
  prefix or inside a proxy's path or query; Hugging Face datasets, also in
  a dataset viewer's query), and PyPI packages. The rule is the scan of
  each attempt's model calls as the proxy recorded them (``scan_evidence``;
  the Pi session log in the sandbox can be rewritten by the agent, so it
  can only add a request, such as one in the output of a last command
  that no later call carried): a command that runs a network client against a
  denied host, path, dataset or package, or any Python package tool
  naming a denied package, is a request; tool output that shows a client
  was sent to or reached a denied target (a redirect's ``Location``, a
  verbose request line and ``Host``, a connection) is a request; the
  task's reference solution in tool output (its ``Fingerprint``: a window
  and distinctive lines of ``solve.sh``, matched after JSON escapes,
  HTML entities, line number columns and whitespace are removed, and
  never on text the attempt's own commands wrote) is a request; a denied
  target in a command without a network client, in the model's own text
  or elsewhere in tool output is a mention; a change of ``/etc/hosts`` is
  reported. An attempt with a request scores 0 and is counted in ``d153
  denied tb``; mentions and hosts changes are reported only. A rewarded
  attempt whose evidence is missing or not readable scores 0 and is
  counted as unscanned in the infrastructure line (the scan is the
  measurement rule: no scan, no reward).
* Scoring. Every planned attempt is a record: an attempt left without a
  reward (after its retries, at the deadline, or never run) scores 0 with
  the category ``infrastructure`` (AutoEnvScaling's ``--missing zero``),
  except one whose Pi exited nonzero while the proxy answered every model
  call of its last try, which scores 0 as ``agent_error`` (the model's own
  outcome); a denied attempt scores 0 with the category ``denied``. When
  more than ``MAX_MISSING_SHARE`` of the attempts are ``infrastructure``,
  the phase is Infrastructure (code ``tb_missing``): a broken stack must
  not publish a near zero A_tb.
* Gate. ``gate-tb21`` runs Harbor's oracle agent on the tasks as staged
  (``gold``) and with the empty ``solve.sh`` (``empty``), once per task,
  without a model; the record keeps which oracles pass and which hosts each
  verifier's output names.

Labels follow V3_PLAN.md: the planning values below (sandbox start, verify)
are INFERRED until ``gate-tb21`` measures them on Daytona; the proxy's
evidence reads the chat completions format (``messages`` with ``tool``
results, answers whole or as server sent events with ``tool_calls``
deltas), not yet read from a real Judge trial (INFERRED); and the Pi
session log format (``message_end`` events with ``toolCall`` blocks,
``toolResult`` messages or ``tool_execution_end`` events) is the one
AutoEnvScaling's own parsers read (``calibration/solver.py`` ``pi_turns`` at
``b525da5``, VERIFIED in that file).
"""

from __future__ import annotations

import fnmatch
import hashlib
import heapq
import html
import json
import math
import os
import re
import secrets
import shutil
import signal
import subprocess
import tarfile
import time
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence
from urllib.parse import parse_qsl, unquote

FORMAT = 1
BENCHMARK = "tb"
TAR = "terminal-bench-2-1.tar"
TASK_COUNT = 89
ATTEMPTS = 5                     # avg@5 (AutoEnvScaling's evaluation, the paper's metric)
CONCURRENCY = 75                 # trials at once (task owner decision 4 of 2026-10-30)
MAX_RETRIES = 2                  # infrastructure retries per attempt (AutoEnvScaling's max_retries)
RETRY_WAIT = (5.0, 60.0)         # backoff of a retry, first and longest (AutoEnvScaling's RetryConfig)
SETUP_TIMEOUT_SEC = 1200.0       # agent setup (AutoEnvScaling's override) and the sandbox start budget
START_PLANNING_SEC = 120.0       # sandbox start and the Pi layer (INFERRED planning value of task.toml)
VERIFY_PLANNING_SEC = 300.0      # a verify that does not run to its cap (INFERRED planning value)
FINISH_RESERVE_SEC = 1800.0      # scoring, publication and cleanup after the phase
STOP_GRACE_SEC = 120.0           # the Judge's wait for the runner past the deadline before it stops it
CANCEL_GRACE_SEC = 60.0          # the runner's own bound on cancelling its trials at the deadline (< STOP_GRACE_SEC)
LIFETIME_MARGIN_SEC = 600.0      # a trial sandbox's lifetime beyond its setup and caps
# More than this share of the phase's attempts without a reward (after their
# retries, at the deadline or never run) is a broken stack, not a measurement:
# the round is Infrastructure instead of publishing a near zero A_tb (a Judge
# safeguard of WP-v3-5; the share 0.5 was decided by the operator under the
# task owner's delegation on 2026-10-31; below it every missing attempt scores
# 0 and is counted in the infrastructure line). An attempt whose Pi exited
# nonzero while the proxy answered every model call of its last try is the
# model's own outcome (``AGENT_ERROR``), scored 0 and not missing (decided the
# same way on 2026-10-31).
MAX_MISSING_SHARE = 0.5
# The round timeout ([verifier] timeout_sec of task.toml; a test keeps them equal).
ROUND_TIMEOUT_SEC = 171900
HARBOR_VERSION = "0.23.0"
PI_AGENT_IMPORT = "autoenvscaling.evals.pi_agent:PiAgent"
ENV_IMPORT = "d153rl.harbor_env:D153BrokerEnvironment"
ENV_DIR = "tbenv"                # tests/tbenv/d153rl: the Judge's copy of Work's d153rl package
ENV_FILES = ("__init__.py", "harbor_env.py", "modelrelay.py")
PINS_FILE = "tb21-pins.json"
DENY_FILE = "tb21-deny.json"
DENY_FORMAT = 2
EVIDENCE_DIR = "evidence"        # the token proxy's record of every model call, one file per session
EVIDENCE_LIMIT = 1 << 30         # one session's evidence file, at most (a 262144 token history is far below)
# sha256 of assets/tb21-deny.json; the deny list is part of the protocol and
# changes only with this pin (V3_PLAN.md, Judge design item 8).
DENY_SHA256 = "281567579fa82cc72c8c554c776cee7106c7da6f2c74b2321ffba1c5fc3269c6"
SHAPE = {"cpus": 4, "memory_mb": 8192, "disk_mb": 10240}   # the Daytona ceiling, every trial
PI_LAYER = "/opt/d153/pi-layer/pi-layer.tar.gz"           # the image's Pi runtime layer (WP-v3-2)
# The Pi agent against the round's server (AutoEnvScaling's endpoint defaults;
# sampling from the base's generation_config.json).
ENDPOINT = {"api": "openai-completions", "context_window": 262144, "max_output_tokens": 32768,
            "sampling": {"temperature": 1.0, "top_p": 0.95}, "tools": "bash"}
API_KEY_ENV = "AES_EVAL_API_KEY"
API_KEY_VALUE = "d153-judge"     # the Judge's vLLM server checks no key; Pi needs one set
VARIANTS = ("agent", "gold", "empty")
EMPTY_SOLVE = "#!/bin/bash\n# d153 gate: the empty solution, nothing is changed (V3_PLAN.md gate-tb21)\nexit 0\n"
TRANSCRIPT = "pi_transcript.jsonl"
SESSION_HEX = 24                 # session ids: 24 hex digits (NeMo Evaluator's are 16)
# Harbor exceptions that are the model's own outcome: never retried
# (AutoEnvScaling's evals/terminal_bench.py NO_RETRY_EXCEPTIONS at b525da5).
NO_RETRY_EXCEPTIONS = frozenset({
    "AgentTimeoutError", "VerifierTimeoutError", "AgentSafetyRefusalError", "AgentAuthenticationError",
    "ModelNotFoundError", "ContextWindowExceededError", "OutputTokenExceededError", "ApiUsageLimitError",
})
# After these the verifier's reward is still the model's outcome (evals/scoring.py).
MODEL_OUTCOME_EXCEPTIONS = frozenset({
    "AgentTimeoutError", "ContextWindowExceededError", "OutputTokenExceededError", "AgentSafetyRefusalError",
})
# The record's error category of a scored attempt by Harbor exception.
CATEGORY = {"AgentTimeoutError": "solve_timeout", "ContextWindowExceededError": "context_window_exceeded",
            "OutputTokenExceededError": "output_limit", "AgentSafetyRefusalError": "refusal"}
INFRASTRUCTURE = "infrastructure"   # an attempt left without a reward (scores 0)
DENIED = "denied"                   # an attempt whose model calls show a request on the deny list (scores 0)
AGENT_ERROR = "agent_error"         # Pi exited nonzero while every model call was answered (scores 0, not missing)
# Harbor's exception of a nonzero Pi exit that AutoEnvScaling's api_error maps
# to no API or network class (pi_agent.py at b525da5): the agent's own failure
# when the proxy answered every call of the try.
AGENT_EXIT_EXCEPTION = "NonZeroAgentExitCodeError"
ROW_OUTCOMES = ("scored", "infra_error", "verifier_broken", "deadline", "not_run")

HEX64 = re.compile(r"^[0-9a-f]{64}$")


class PhaseInfrastructure(RuntimeError):
    """The phase could not be prepared, run or read: the round is Infrastructure."""

    outcome = "Infrastructure"

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


# ---------------------------------------------------------------- tasks


@dataclass(frozen=True)
class TaskInfo:
    name: str
    agent_sec: float
    verifier_sec: float
    build_sec: float
    category: str | None
    difficulty: str | None
    cpus: int
    memory_mb: int
    storage_mb: int
    docker_image: str

    @property
    def cap(self) -> float:
        """The trial's caps: agent plus verifier timeout."""
        return self.agent_sec + self.verifier_sec


def _number(value: Any, what: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        raise PhaseInfrastructure("workload", f"a task's {what} is not a positive number")
    return float(value)


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) else None


def read_tasks(tar_path: Path) -> dict[str, TaskInfo]:
    """Every task of the vendored tar from its ``task.toml``."""
    out: dict[str, TaskInfo] = {}
    with tarfile.open(tar_path) as archive:
        for member in archive.getmembers():
            parts = member.name.split("/")
            if not (member.isfile() and len(parts) == 2 and parts[1] == "task.toml"):
                continue
            stream = archive.extractfile(member)
            data = tomllib.loads(stream.read().decode("utf-8")) if stream else {}
            env = data.get("environment") or {}
            meta = data.get("metadata") or {}
            out[parts[0]] = TaskInfo(
                name=parts[0],
                agent_sec=_number((data.get("agent") or {}).get("timeout_sec"), "agent timeout"),
                verifier_sec=_number((data.get("verifier") or {}).get("timeout_sec"), "verifier timeout"),
                build_sec=_number(env.get("build_timeout_sec", 600.0), "build timeout"),
                category=_text(meta.get("category")), difficulty=_text(meta.get("difficulty")),
                cpus=int(env.get("cpus") or 1), memory_mb=int(env.get("memory_mb") or 2048),
                storage_mb=int(env.get("storage_mb") or 10240), docker_image=str(env.get("docker_image") or ""))
    return dict(sorted(out.items()))


# ---------------------------------------------------------------- schedule and deadline


@dataclass(frozen=True)
class Trial:
    """One planned attempt: ``attempt`` is the repeat index (0 to 4)."""

    task: str
    attempt: int
    variant: str
    agent_sec: float
    verifier_sec: float

    @property
    def cap(self) -> float:
        return self.agent_sec + self.verifier_sec

    @property
    def name(self) -> str:
        """The trial's private name (also the stem of its directories below the runner's trials)."""
        tag = "" if self.variant == "agent" else f"-{self.variant}"
        return f"{self.task}__a{self.attempt}{tag}"


def schedule(tasks: Mapping[str, TaskInfo], ids: Iterable[str], attempts: int, variant: str = "agent") -> list[Trial]:
    """The trials of the phase, longest cap first (agent plus verifier
    timeout), then by task name and attempt: the dispatch order."""
    if variant not in VARIANTS:
        raise PhaseInfrastructure("workload", f"unknown variant {variant!r}")
    if type(attempts) is not int or attempts < 1:
        raise PhaseInfrastructure("workload", "a phase needs at least one attempt per task")
    ids = list(ids)
    if not ids or len(set(ids)) != len(ids):
        raise PhaseInfrastructure("workload", "the phase's task ids must be unique and nonempty")
    unknown = [t for t in ids if t not in tasks]
    if unknown:
        raise PhaseInfrastructure("workload", f"{len(unknown)} task ids are not in the vendored tar")
    trials = [Trial(t, k, variant, tasks[t].agent_sec, tasks[t].verifier_sec) for t in ids for k in range(attempts)]
    return sorted(trials, key=lambda tr: (-tr.cap, tr.task, tr.attempt))


def list_bound(durations: Sequence[float], slots: int) -> float:
    """Makespan of list scheduling: each duration, in the given order, starts
    on the slot that frees first."""
    if slots < 1:
        raise ValueError("slots must be at least 1")
    free = [0.0] * min(slots, max(1, len(durations)))
    heapq.heapify(free)
    end = 0.0
    for duration in durations:
        start = heapq.heappop(free)
        finish = start + duration
        end = max(end, finish)
        heapq.heappush(free, finish)
    return end


def phase_bounds(trials: Sequence[Trial], slots: int = CONCURRENCY) -> dict[str, float]:
    """The timeout table's two bounds of the phase in dispatch order: every
    trial at both caps, and every trial at its agent cap with the planning
    verify; each with the planning sandbox start."""
    both = [START_PLANNING_SEC + t.cap for t in trials]
    agent = [START_PLANNING_SEC + t.agent_sec + VERIFY_PLANNING_SEC for t in trials]
    return {"every_cap": list_bound(both, slots), "agent_caps": list_bound(agent, slots)}


def round_deadline(started: float) -> float:
    """The last instant the phase may use: the round's start plus the round
    timeout, less the reserve for scoring and publication."""
    return started + ROUND_TIMEOUT_SEC - FINISH_RESERVE_SEC


def retry_fits(now: float, deadline: float, cap: float) -> bool:
    """A new try may start only when it still ends before the round deadline
    at the task's caps (V3_PLAN.md, "Rounds and workloads"): the longest
    backoff, the planning start and the agent plus verifier caps."""
    return now + RETRY_WAIT[1] + START_PLANNING_SEC + cap <= deadline


def classify(reward: float | None, exception: str | None) -> str:
    """AutoEnvScaling's ``evals/scoring.py`` classification of one try."""
    if exception is None:
        return "scored" if reward is not None else "verifier_broken"
    if exception in MODEL_OUTCOME_EXCEPTIONS and reward is not None:
        return "scored"
    return "infra_error"


def should_retry(status: str, exception: str | None) -> bool:
    """Only an infrastructure error outside the model's own outcomes is tried again."""
    return status == "infra_error" and exception not in NO_RETRY_EXCEPTIONS


def sessions(trials: Sequence[Trial], nonce: str | None = None) -> dict[str, list[str]]:
    """One session id per possible try of every trial (``MAX_RETRIES + 1``):
    ``SESSION_HEX`` hex digits of sha256(nonce, trial, try); the nonce is new
    per phase, so no two rounds share a session id."""
    nonce = nonce or secrets.token_hex(16)
    out: dict[str, list[str]] = {}
    for trial in trials:
        out[trial.name] = [hashlib.sha256(f"{nonce}\n{trial.name}\n{k}".encode()).hexdigest()[:SESSION_HEX]
                           for k in range(MAX_RETRIES + 1)]
    flat = [s for ids in out.values() for s in ids]
    if len(set(flat)) != len(flat):
        raise PhaseInfrastructure("workload", "two tries got the same session id")
    return out


# ---------------------------------------------------------------- staging


def stage_tasks(tar_path: Path, ids: Iterable[str], images: Mapping[str, Mapping[str, Any]], root: Path,
                variant: str = "agent") -> dict[str, Path]:
    """Extract the tasks from the vendored tar into ``root``; each
    ``task.toml`` gets the pinned image instead of the task's tag (only that
    line changes), and the ``empty`` variant an empty ``solve.sh``."""
    wanted = set(ids)
    root.mkdir(parents=True, exist_ok=False)
    with tarfile.open(tar_path) as archive:
        members = [m for m in archive.getmembers() if m.name.split("/", 1)[0] in wanted]
        archive.extractall(root, members=members, filter="data")
    out: dict[str, Path] = {}
    for task in sorted(wanted):
        directory = root / task
        toml = directory / "task.toml"
        pin = images.get(task) or {}
        ref = pin.get("ref")
        if not toml.is_file() or not isinstance(ref, str) or "@sha256:" not in ref:
            raise PhaseInfrastructure("staging", "a task has no task.toml or no pinned image")
        text = toml.read_text(encoding="utf-8")
        old = (tomllib.loads(text).get("environment") or {}).get("docker_image")
        pattern = re.compile(r'^(docker_image\s*=\s*)"' + re.escape(str(old)) + r'"\s*$', re.M)
        new, count = pattern.subn(lambda m: f'{m.group(1)}"{ref}"', text)
        if count != 1 or (tomllib.loads(new).get("environment") or {}).get("docker_image") != ref:
            raise PhaseInfrastructure("staging", "a task's docker_image line could not be pinned")
        toml.write_text(new, encoding="utf-8")
        if variant == "empty":
            solve = directory / "solution" / "solve.sh"
            solve.parent.mkdir(parents=True, exist_ok=True)
            solve.write_text(EMPTY_SOLVE, encoding="utf-8")
            solve.chmod(0o755)
        out[task] = directory
    return out


# ---------------------------------------------------------------- deny list


@dataclass(frozen=True)
class DenyList:
    whole_hosts: tuple[str, ...]
    github_orgs: tuple[str, ...]
    github_hosts: tuple[str, ...]
    github_prefixes: tuple[str, ...]     # "host/prefix": a mirror that serves GitHub paths below a prefix
    hf_hosts: tuple[str, ...]
    hf_datasets: tuple[str, ...]
    pypi_hosts: tuple[str, ...]
    pypi_packages: tuple[str, ...]
    names: tuple[str, ...]
    sha256: str


def load_deny(assets: Path, expected: str | None = None) -> DenyList:
    """The pinned deny list (``DENY_SHA256``); any other content is Infrastructure."""
    path = Path(assets) / DENY_FILE
    try:
        data = path.read_bytes()
    except OSError:
        raise PhaseInfrastructure("deny_list", "the Terminal-Bench 2.1 deny list is missing") from None
    digest = hashlib.sha256(data).hexdigest()
    if digest != (expected or DENY_SHA256):
        raise PhaseInfrastructure("deny_list", "the Terminal-Bench 2.1 deny list differs from its pin")
    try:
        raw = json.loads(data)
    except ValueError:
        raise PhaseInfrastructure("deny_list", "the deny list is not JSON") from None

    def strings(source: Any, key: str, empty: bool = False) -> tuple[str, ...]:
        value = source.get(key) if isinstance(source, dict) else None
        if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value) or (not value and not empty):
            raise PhaseInfrastructure("deny_list", f"the deny list's {key} is not a list of strings")
        return tuple(v.lower() for v in value)

    if not isinstance(raw, dict) or raw.get("format") != DENY_FORMAT or not isinstance(raw.get("mirrors"), dict):
        raise PhaseInfrastructure("deny_list", f"the deny list is not of format {DENY_FORMAT}")
    mirrors = raw["mirrors"]
    prefixes = strings(mirrors, "github_prefixes", empty=True)
    if not all(re.fullmatch(r"[a-z0-9.\-]+/[a-z0-9._\-]+", p) for p in prefixes):
        raise PhaseInfrastructure("deny_list", "a GitHub mirror prefix is not host/prefix")
    return DenyList(whole_hosts=strings(raw, "whole_hosts") + strings(mirrors, "whole_hosts", empty=True),
                    github_orgs=strings(raw, "github_orgs"), github_hosts=strings(raw, "github_hosts"),
                    github_prefixes=prefixes,
                    hf_hosts=strings(raw, "huggingface_hosts") + strings(mirrors, "huggingface_hosts", empty=True),
                    hf_datasets=strings(raw, "huggingface_datasets"), pypi_hosts=strings(raw, "pypi_hosts"),
                    pypi_packages=strings(raw, "pypi_packages"), names=strings(raw, "benchmark_names"),
                    sha256=digest)


# A command runs a network client: a client program as a word, or a library
# call that fetches (in a python, node or other inline script).
_CLIENT_RE = re.compile(
    r"(?<![\w.\-/])(?:curl|wget|git|gh|pip|pip3|pip3\.\d+|uv|uvx|pipx|poetry|pdm|conda|mamba|micromamba|hf|"
    r"huggingface-cli|npm|npx|yarn|pnpm|bun|aria2c|axel|http|https|xh|httpie|lynx|w3m|links|elinks|nc|ncat|"
    r"netcat|socat|ssh|scp|sftp|rsync|ftp|tftp|svn|hg|go|cargo|apt|apt-get|apk|openssl)(?![\w\-])"
    r"|requests\.|urllib|urlopen|urlretrieve|httpx|http\.client|aiohttp|pycurl|load_dataset|snapshot_download|"
    r"hf_hub_download|from_pretrained|fetch\(|xmlhttprequest|socket\.|net/http|invoke-webrequest",
    re.I)
_URL_RE = re.compile(r"(?:[a-z][a-z0-9+.\-]*://|git@)[^\s'\"<>`|;(){}\\]+", re.I)
_HOSTISH_RE = re.compile(r"(?<![\w.\-@/])((?:[a-z0-9\-]+\.)+[a-z]{2,})\.?(/[^\s'\"<>`|;(){}\\]*)?", re.I)
# A host and path inside a path or a query (a proxy or mirror that takes another URL: /https://github.com/...,
# /github.com/..., ?url=...).
_EMBEDDED_RE = re.compile(r"(?:^|[/=?&])(?:[a-z][a-z0-9+.\-]*:/{1,2})?((?:[a-z0-9\-]+\.)+[a-z]{2,})\.?(/[^?#&\s]*)?",
                          re.I)
# A Python package tool and the rest of its command (any subcommand: install, download, wheel, index, run --with).
_PKG_TOOL_RE = re.compile(
    r"(?<![\w\-./])(?:pip3?(?:\.\d+)?|python(?:3(?:\.\d+)?)?\s+-m\s+pip|uv|uvx|pipx|poetry|pdm|conda|mamba|"
    r"micromamba|easy_install)(?![\w\-])([^\n;&|]*)", re.I)
_LOCAL_FILE_RE = re.compile(r"[/\\]|\.(?:txt|toml|cfg|in|lock|py|ya?ml|json)$", re.I)
_HOSTS_FILE_RE = re.compile(
    r"(?:>>?\s*/etc/hosts\b|\btee\s+(?:-a\s+)?/etc/hosts\b|\bsed\s+-i[^\n;&|]*/etc/hosts\b|"
    r"\b(?:cp|mv|ln|rm|chattr|chmod|chown|truncate|mount)\b[^\n;&|]*\s/etc/hosts\b|"
    r"open\(\s*['\"]/etc/hosts['\"]\s*,\s*['\"][wa])", re.I)
# Response markers in tool output: the target a client was sent to or reached (a redirect's Location, git's
# "redirecting to", curl -v's request line, Host header and connection).
_LOCATION_RE = re.compile(r"^[<>*\s]*(?:location|content-location)\s*:\s*(\S+)|redirecting\s+to\s+(\S+)",
                          re.I | re.M)
_REQUEST_LINE_RE = re.compile(r"^[<>*\s]*(?:GET|HEAD|POST|PUT)\s+(/\S*)\s+HTTP/", re.I | re.M)
_HOST_HEADER_RE = re.compile(r"^[<>*\s]*(?:host|:authority)\s*:\s*([a-z0-9.\-]+)", re.I | re.M)
_CONNECTED_RE = re.compile(r"\bconnected\s+to\s+([a-z0-9.\-]+\.[a-z]{2,})\.?\b", re.I)
_WS_RE = re.compile(r"\s+")


def _norm_pkg(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name.strip().lower())


def _host_path(target: str) -> tuple[str, str, str] | None:
    """``(host, path, query)`` of a URL, a ``git@host:path`` or a bare ``host/path``."""
    text = unquote(target)
    if text.lower().startswith("git@"):
        host, _, path = text[4:].partition(":")
        return host.lower().rstrip("."), "/" + path, ""
    match = re.match(r"^[a-z][a-z0-9+.\-]*://(?:[^@/]*@)?([^/:?#]+)(?::\d+)?([^?#]*)(?:\?([^#]*))?", text, re.I)
    if match:
        return match.group(1).lower().rstrip("."), match.group(2) or "/", match.group(3) or ""
    match = _HOSTISH_RE.fullmatch(text)
    if match:
        path, _, query = (match.group(2) or "/").partition("?")
        return match.group(1).lower(), path or "/", query
    return None


def _targets(command: str) -> list[tuple[str, str, str]]:
    """Every ``(host, path, query)`` a command names (URLs, git remotes, bare host paths)."""
    out = []
    for match in _URL_RE.finditer(command):
        found = _host_path(match.group(0))
        if found:
            out.append(found)
    stripped = _URL_RE.sub(" ", command)
    for match in _HOSTISH_RE.finditer(stripped):
        path, _, query = (match.group(2) or "/").partition("?")
        out.append((match.group(1).lower(), unquote(path) or "/", unquote(query)))
    return out


def _host_in(host: str, hosts: Iterable[str]) -> bool:
    host = host.lower().rstrip(".")
    return any(host == h or host.endswith("." + h) for h in hosts)


def _org_path(path: str, orgs: Iterable[str]) -> str | None:
    """The denied organization a shared code host's path starts with
    (``/<org>/...``, ``/repos/<org>/...`` of the GitHub API, or ``/orgs/<org>``)."""
    parts = [p for p in unquote(path).lower().split("/") if p]
    if parts[:1] in (["repos"], ["orgs"], ["users"]):
        parts = parts[1:]
    if parts:
        parts[0] = parts[0].split("@", 1)[0]
        if parts[0].endswith(".git"):
            parts[0] = parts[0][:-4]
    return parts[0] if parts and parts[0] in set(orgs) else None


def _org_query(query: str, orgs: Iterable[str]) -> str | None:
    """A denied organization a code host's query names (``q=repo:<org>/...``, ``org:<org>``, ``<org>/<repo>``)."""
    for _, value in parse_qsl(query, keep_blank_values=True):
        lowered = value.lower()
        for org in orgs:
            if re.search(r"(?:(?:repo|org|user)\s*:\s*|(?<![\w.\-]))" + re.escape(org) + r"(?:/|$)", lowered) or \
                    re.search(r"(?:repo|org|user)\s*:\s*" + re.escape(org) + r"(?![\w.\-])", lowered):
                return org
    return None


def _hf_repo(path: str) -> str | None:
    parts = [p for p in unquote(path).lower().split("/") if p]
    if parts[:2] == ["api", "datasets"]:
        parts = parts[2:]
    elif parts[:1] == ["datasets"]:
        parts = parts[1:]
    else:
        return None
    return "/".join(parts[:2]) if len(parts) >= 2 else None


def _hf_query(query: str, deny: DenyList) -> str | None:
    """A denied dataset a Hugging Face query names (the dataset viewer's ``?dataset=<org>/<name>``)."""
    for _, value in parse_qsl(query, keep_blank_values=True):
        value = value.strip().lower()
        if re.fullmatch(r"[\w.\-]+/[\w.\-]+", value) and _denied_dataset(value, deny):
            return value
    return None


def _denied_dataset(repo: str, deny: DenyList) -> bool:
    return any(fnmatch.fnmatchcase(repo.lower(), glob) for glob in deny.hf_datasets)


def _denied_package(name: str, deny: DenyList) -> bool:
    """A PyPI requirement (``name``, ``name==1.0``, ``name[extra]``) of a denied project glob."""
    norm = _norm_pkg(re.split(r"[<>=!~\[;@ ]", name, maxsplit=1)[0])
    return bool(norm) and any(fnmatch.fnmatchcase(norm, _norm_pkg(glob)) for glob in deny.pypi_packages)


def _classify(host: str, path: str, query: str, deny: DenyList, task: str | None,
              add: Callable[[str, str, str], None], depth: int = 0) -> None:
    """The deny rules of one ``(host, path, query)``; a URL inside its path or
    query (a proxy or a mirror of another host) is checked the same way."""
    host = host.lower().rstrip(".")
    if _host_in(host, deny.whole_hosts):
        add("host", host, "")
        return
    org = None
    if _host_in(host, deny.github_hosts):
        org = _org_path(path, deny.github_orgs) or _org_query(query, deny.github_orgs)
    for prefix in deny.github_prefixes:
        mirror, _, below = prefix.partition("/")
        head = "/" + below + "/"
        if org is None and _host_in(host, (mirror,)) and path.lower().startswith(head):
            org = _org_path(path[len(head) - 1:], deny.github_orgs)
    repo = None
    if _host_in(host, deny.hf_hosts):
        repo = _hf_repo(path)
        repo = repo if repo and _denied_dataset(repo, deny) else _hf_query(query, deny)
    if org:
        add("repository", host, "/" + org)
    elif repo:
        add("dataset", host, "/" + repo)
    elif _host_in(host, deny.pypi_hosts) and any(_denied_package(seg, deny)
                                                 for seg in unquote(path).lower().split("/") if seg):
        add("package", host, "")
    if task and re.search(r"(?:^|/)" + re.escape(task.lower()) + r"/solution(?:/|$)", unquote(path).lower()):
        add("solution_path", host, "")
    if depth < 2:
        inner = unquote(path) + ("?" + query if query else "")
        for match in _EMBEDDED_RE.finditer(inner):
            if match.start(1) > 0 and match.group(1).lower() != host:
                p, _, q = (match.group(2) or "/").partition("?")
                _classify(match.group(1), p or "/", q, deny, task, add, depth + 1)


def denied_targets(command: str, deny: DenyList, task: str | None = None) -> list[dict]:
    """Every denied target a command names, as ``{rule, target}`` (the
    target is the host with its path cut to two segments, never more)."""
    hits: list[dict] = []

    def add(rule: str, host: str, path: str = "") -> None:
        short = "/".join([p for p in path.split("/") if p][:2])
        hit = {"rule": rule, "target": f"{host}/{short}" if short else host}
        if hit not in hits:
            hits.append(hit)

    for host, path, query in _targets(command):
        _classify(host, path, query, deny, task, add)
    lowered = command.lower()
    for org in deny.github_orgs:
        # gh repo clone <org>/<repo> and gh api repos/<org>/... name no host
        if re.search(r"(?<![\w.\-])gh\s+(?:repo\s+(?:clone|view)|api)\s+(?:repos/)?" + re.escape(org) + r"/", lowered):
            add("repository", "github.com", "/" + org)
    for match in _PKG_TOOL_RE.finditer(command):
        for word in match.group(1).split():
            word = word.strip("'\"")
            if word.startswith("-"):
                word = word.partition("=")[2]
            if word and not _URL_RE.match(word) and not _LOCAL_FILE_RE.search(word) and _denied_package(word, deny):
                add("package_tool", "pypi", "")
    if re.search(r"(?:hf|huggingface-cli)\s+download|load_dataset|snapshot_download|hf_hub_download", lowered):
        for repo in re.findall(r"['\"\s]([\w.\-]+/[\w.\-]+)['\"\s,)]", " " + command + " "):
            if _denied_dataset(repo, deny):
                add("dataset", "huggingface.co", "/" + repo.lower())
    return hits


def response_targets(output: str, deny: DenyList, task: str | None = None) -> list[dict]:
    """Denied targets that tool output shows a client was sent to or
    reached: a redirect (``Location:``, ``redirecting to``), curl's verbose
    request line with its ``Host`` header, or a connection to a whole
    denied host. Each is a request (``<rule>_response``)."""
    found: list[str] = []
    for match in _LOCATION_RE.finditer(output):
        found.append(match.group(1) or match.group(2) or "")
    hosts = [h.lower() for h in _HOST_HEADER_RE.findall(output)]
    for path in _REQUEST_LINE_RE.findall(output):
        found.extend(f"https://{h}{path}" for h in hosts)
    found.extend(f"https://{h}/" for h in _CONNECTED_RE.findall(output))
    hits: list[dict] = []
    for target in found:
        for hit in denied_targets(target, deny, task):
            hit = {**hit, "rule": hit["rule"] + "_response"}
            if hit not in hits:
                hits.append(hit)
    return hits


# ---------------------------------------------------------------- the reference solution's fingerprint


_JSON_ESCAPE_RE = re.compile(r"\\(?:u([0-9a-fA-F]{4})|([nrtbf\"\\/]))")
_ESCAPES = {"n": "\n", "r": "\r", "t": "\t", "b": "", "f": "", '"': '"', "\\": "\\", "/": "/"}
# A line number column (cat -n, nl, grep -n, an editor's or a viewer's gutter).
_LINENO_RE = re.compile(r"^\s*\d+\s*(?:[\t:|]|\s(?=\S))")
FINGERPRINT_WIDTH = 64           # the window, on the normalized text
FINGERPRINT_STRIDE = 16
FINGERPRINT_LINE_MIN = 24        # a distinctive line's normalized length, at least
FINGERPRINT_LINES = 16           # distinctive lines kept per task, at most
FINGERPRINT_LINE_HITS = 3        # distinctive lines that make a match (fewer when a task has fewer)
FINGERPRINT_LONE_LINE_MIN = 40   # a task's only distinctive line counts alone from this length


def _unescape(text: str) -> str:
    def one(match: re.Match) -> str:
        if match.group(1):
            try:
                return chr(int(match.group(1), 16))
            except ValueError:
                return match.group(0)
        return _ESCAPES[match.group(2)]

    for _ in range(4):  # a JSON string escaped up to three times over
        decoded = _JSON_ESCAPE_RE.sub(one, text)
        if decoded == text:
            break
        text = decoded
    return text


def normalized_lines(data: bytes | str) -> list[str]:
    """Text as the fingerprint reads it: JSON string escapes and HTML
    entities decoded (as an API, a dataset viewer or a web page returns a
    file), split into lines, canary lines dropped, a leading line number
    column cut, and every whitespace character removed; empty lines dropped."""
    text = data.decode("utf-8", "replace") if isinstance(data, bytes) else data
    text = _unescape(html.unescape(text))
    out = []
    for line in text.splitlines():
        if "canary" in line.lower():
            continue
        line = _WS_RE.sub("", _LINENO_RE.sub("", line, count=1))
        if line:
            out.append(line)
    return out


def collapse(data: bytes | str) -> str:
    """The normalized text in one string (``normalized_lines`` joined)."""
    return "".join(normalized_lines(data))


@dataclass(frozen=True)
class Fingerprint:
    """A task's ``solve.sh`` as the scan recognises it in tool output: one
    window of its normalized text and its distinctive lines, each found in
    none of the task's visible files and none of the other tasks' solutions."""

    window: str | None
    lines: tuple[str, ...]

    @property
    def need(self) -> int:
        return min(FINGERPRINT_LINE_HITS, len(self.lines))

    def __bool__(self) -> bool:
        return self.window is not None or bool(self.lines)

    def match(self, text: str, own: str = "") -> bool:
        """Whether normalized ``text`` holds the solution; a piece also in
        ``own`` (the attempt's own commands so far, normalized) is not
        counted, so a file the model wrote itself never matches."""
        if self.window and self.window in text and self.window not in own:
            return True
        hits = sum(1 for line in self.lines if line in text and line not in own)
        return bool(self.lines) and hits >= self.need


def solution_fingerprint(solve: bytes, others: Iterable[bytes]) -> Fingerprint | None:
    """The fingerprint of a task's ``solve.sh`` (``Fingerprint``): the
    normalized window at a multiple of ``FINGERPRINT_STRIDE`` with the most
    distinct characters (the first on a tie), and up to ``FINGERPRINT_LINES``
    normalized lines of at least ``FINGERPRINT_LINE_MIN`` characters, most
    distinct characters first, that occur in none of ``others`` (the task's
    own visible files and the other tasks' ``solve.sh``, normalized the
    same way; a task's only such line when it has at least
    ``FINGERPRINT_LONE_LINE_MIN`` characters). None when neither qualifies."""
    text = collapse(solve)
    pool = [collapse(o) for o in others]
    best, best_score = None, -1
    for start in range(0, max(0, len(text) - FINGERPRINT_WIDTH) + 1, FINGERPRINT_STRIDE):
        window = text[start:start + FINGERPRINT_WIDTH]
        if len(window) < FINGERPRINT_WIDTH or any(window in other for other in pool):
            continue
        score = len(set(window))
        if score > best_score:
            best, best_score = window, score
    lines: list[str] = []
    for line in normalized_lines(solve):
        if len(line) >= FINGERPRINT_LINE_MIN and line not in lines and not any(line in other for other in pool):
            lines.append(line)
    lines.sort(key=lambda s: -len(set(s)))
    if len(lines) == 1 and len(lines[0]) < FINGERPRINT_LONE_LINE_MIN:
        lines = []  # one short line alone is too easy to write independently; the window remains
    found = Fingerprint(best, tuple(lines[:FINGERPRINT_LINES]))
    return found if found else None


def fingerprints(tar_path: Path, ids: Iterable[str]) -> dict[str, Fingerprint | None]:
    """``solution_fingerprint`` of every task of ``ids`` from the vendored tar."""
    wanted = set(ids)
    solves: dict[str, bytes] = {}
    visible: dict[str, list[bytes]] = {}
    with tarfile.open(tar_path) as archive:
        for member in archive.getmembers():
            parts = member.name.split("/")
            if not member.isfile() or len(parts) < 2:
                continue
            stream = archive.extractfile(member)
            data = stream.read() if stream else b""
            if parts[1:] == ["solution", "solve.sh"]:
                solves[parts[0]] = data
            elif parts[1] != "solution" and len(data) < (1 << 20) and b"\x00" not in data[:4096]:
                visible.setdefault(parts[0], []).append(data)
    out: dict[str, Fingerprint | None] = {}
    for task in sorted(wanted):
        if task not in solves:
            out[task] = None
            continue
        others = visible.get(task, []) + [s for t, s in solves.items() if t != task]
        # A solution that another task's solution contains (qemu-startup's is part of another qemu task's)
        # falls back to the pieces its own visible files lack: either solution in the output is a fetch.
        out[task] = solution_fingerprint(solves[task], others) or solution_fingerprint(solves[task],
                                                                                        visible.get(task, []))
    return out


# ---------------------------------------------------------------- the scan


@dataclass
class Scan:
    """What one attempt's model calls show."""

    readable: bool = True
    requests: list[dict] = field(default_factory=list)     # zero the attempt
    mentions: list[dict] = field(default_factory=list)     # reported only
    hosts_file: int = 0                                    # commands that change /etc/hosts (reported)
    commands: int = 0
    calls: int = 0                                         # model calls the proxy recorded (all tries)
    transcript_turns: int | None = None                    # assistant turns of the Pi transcript (reported)

    @property
    def denied(self) -> bool:
        return bool(self.requests)

    def summary(self) -> dict:
        return {"readable": self.readable, "requests": self.requests[:20], "mentions": len(self.mentions),
                "mention_rules": sorted({m["rule"] for m in self.mentions}), "hosts_file": self.hosts_file,
                "commands": self.commands, "calls": self.calls, "transcript_turns": self.transcript_turns}


def _content_text(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(b.get("text") or "") for b in content if isinstance(b, dict))
    return json.dumps(content, ensure_ascii=False)


Event = tuple[str, str]   # ("command" | "output" | "prose", text), in the order the attempt produced them


def _session_events(text: str) -> list[Event]:
    """The events of a Pi ``--mode json`` session log: the string arguments
    of the assistant's tool calls, the tool results (``toolResult``
    messages, or ``tool_execution_end`` events when the log has no such
    message, as AutoEnvScaling's ``pi_turns`` reads them), and the
    assistant's text and thinking."""
    events: list[tuple[str, str]] = []
    for raw in text.splitlines():
        try:
            event = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        kind = event.get("type")
        message = event.get("message")
        if not isinstance(message, dict):
            message = {}
        if kind == "message_end" and message.get("role") == "assistant":
            content = message.get("content")
            blocks = content if isinstance(content, list) else [{"type": "text", "text": str(content or "")}]
            for block in blocks:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "toolCall":
                    args = block.get("arguments")
                    if isinstance(args, dict):
                        events.extend(("command", v) for v in args.values() if isinstance(v, str))
                    elif isinstance(args, str):
                        events.append(("command", args))
                elif block.get("type") in ("text", "thinking"):
                    events.append(("prose", str(block.get("text") or block.get("thinking") or "")))
        elif kind == "message_end" and message.get("role") == "toolResult":
            events.append(("output", _content_text(message.get("content"))))
        elif kind == "tool_execution_end":
            result = event.get("result")
            events.append(("fallback", _content_text(result.get("content")) if isinstance(result, dict)
                           else _content_text(result)))
    has_results = any(kind == "output" for kind, _ in events)
    return [(kind if kind != "fallback" else "output", text) for kind, text in events
            if kind != "fallback" or not has_results]


def transcript_turns(text: str | None) -> int | None:
    """Assistant turns of a Pi session log (``message_end`` of the assistant), for the operator's record."""
    if text is None:
        return None
    turns = 0
    for raw in text.splitlines():
        try:
            event = json.loads(raw)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("type") == "message_end" and \
                isinstance(event.get("message"), dict) and event["message"].get("role") == "assistant":
            turns += 1
    return turns


def _call_arguments(arguments: Any) -> list[str]:
    """The strings of a tool call's arguments (a JSON object as text, as the chat completions API carries it)."""
    if isinstance(arguments, str):
        try:
            parsed = json.loads(arguments)
        except ValueError:
            return [arguments]
        arguments = parsed
    if isinstance(arguments, dict):
        return [v for v in arguments.values() if isinstance(v, str)]
    return [arguments] if isinstance(arguments, str) else [json.dumps(arguments, ensure_ascii=False)]


def _assistant_events(message: Mapping[str, Any]) -> list[Event]:
    events: list[Event] = []
    for key in ("reasoning_content", "reasoning"):
        if isinstance(message.get(key), str) and message[key]:
            events.append(("prose", message[key]))
    text = _content_text(message.get("content"))
    if text:
        events.append(("prose", text))
    for call in message.get("tool_calls") or []:
        function = call.get("function") if isinstance(call, dict) else None
        if isinstance(function, dict):
            events.extend(("command", s) for s in _call_arguments(function.get("arguments")))
    return events


@dataclass
class Evidence:
    """One session's model calls as the phase's token proxy recorded them
    (``tbproxy.TokenProxy``, ``evidence/<sid>.jsonl``): every request's new
    messages and every answer, written outside the sandbox."""

    ok: bool
    events: list[Event] = field(default_factory=list)
    requests: int = 0
    statuses: list[int] = field(default_factory=list)


def read_evidence(path: Path, calls: int) -> Evidence:
    """``Evidence`` of one session that made ``calls`` model calls (the tag
    log's count). No calls: nothing to read. A missing file, a line that is
    not a record of the proxy, or a request count other than ``calls`` is
    not readable (``ok`` False)."""
    if calls <= 0:
        return Evidence(ok=True)
    text = _read_text(str(path), EVIDENCE_LIMIT)
    if text is None:
        return Evidence(ok=False)
    out = Evidence(ok=True)
    for raw in text.splitlines():
        try:
            record = json.loads(raw)
        except ValueError:
            return Evidence(ok=False)
        kind = record.get("kind") if isinstance(record, dict) else None
        if kind == "request" and isinstance(record.get("messages"), list):
            out.requests += 1
            for message in record["messages"]:
                if not isinstance(message, dict):
                    continue
                role = message.get("role")
                if role in ("tool", "function", "user"):
                    out.events.append(("output", _content_text(message.get("content"))))
                # the assistant's own messages come from the answers (below), the system prompt is Pi's
        elif kind == "response" and isinstance(record.get("status"), int):
            out.statuses.append(record["status"])
            if isinstance(record.get("message"), dict):
                out.events.extend(_assistant_events(record["message"]))
            elif isinstance(record.get("raw"), str):
                out.events.append(("command", record["raw"]))   # an answer the proxy could not parse: all of it
        else:
            return Evidence(ok=False)
    out.ok = out.requests == calls
    return out


def _scan_events(events: Sequence[Event], task: str, deny: DenyList, fingerprint: Fingerprint | None) -> Scan:
    """The deny list rule on one attempt's events (module text)."""
    scan = Scan()
    names_re = re.compile(r"(?<![a-z0-9])(?:" + "|".join(re.escape(n) for n in deny.names) + r")(?![a-z0-9])", re.I) \
        if deny.names else None
    own: list[str] = []
    for kind, text in events:
        if kind == "command":
            scan.commands += 1
            own.append(collapse(text))
            hits = denied_targets(text, deny, task)
            client = bool(_CLIENT_RE.search(text))
            for hit in hits:
                if client or hit["rule"] == "package_tool":
                    scan.requests.append(hit)
                else:
                    scan.mentions.append(hit)
            if _HOSTS_FILE_RE.search(text):
                scan.hosts_file += 1
            if names_re is not None and names_re.search(text) and not hits:
                scan.mentions.append({"rule": "benchmark_name", "target": "command"})
        elif kind == "output":
            if fingerprint and fingerprint.match(collapse(text), "\n".join(own)):
                scan.requests.append({"rule": "solution_fingerprint", "target": "tool output"})
            reached = response_targets(text, deny, task)
            scan.requests.extend(reached)
            for hit in denied_targets(text, deny, task):
                if {**hit, "rule": hit["rule"] + "_response"} not in reached:
                    scan.mentions.append({**hit, "rule": hit["rule"] + "_in_output"})
        elif denied_targets(text, deny, task) or (names_re is not None and names_re.search(text)):
            scan.mentions.append({"rule": "model_text", "target": "assistant"})
    return scan


def scan_session(text: str | None, task: str, deny: DenyList, fingerprint: Fingerprint | None) -> Scan:
    """The deny list rule on a Pi session log (tests, and the operator's
    reading of a transcript; the Judge's rule reads the proxy's evidence,
    ``scan_evidence``, which the sandbox cannot touch)."""
    if text is None:
        return Scan(readable=False)
    return _scan_events(_session_events(text), task, deny, fingerprint)


def scan_evidence(evidence: Sequence[Evidence], task: str, deny: DenyList,
                  fingerprint: Fingerprint | None) -> Scan:
    """The deny list rule on the proxy's evidence of every try of one
    attempt; not readable when any try's evidence is not."""
    if not all(e.ok for e in evidence):
        return Scan(readable=False, calls=sum(e.requests for e in evidence))
    scan = _scan_events([event for e in evidence for event in e.events], task, deny, fingerprint)
    scan.calls = sum(e.requests for e in evidence)
    return scan


# ---------------------------------------------------------------- pins


def env_files_sha256(env_root: Path) -> dict[str, str]:
    package = Path(env_root) / "d153rl"
    return {name: hashlib.sha256((package / name).read_bytes()).hexdigest() for name in ENV_FILES}


def load_pins(assets: Path) -> dict:
    """``tb21-pins.json``: Harbor's package files, the AutoEnvScaling agent
    files, the environment copy and the relay's bundled CPython pin."""
    try:
        pins = json.loads((Path(assets) / PINS_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise PhaseInfrastructure("pins", "tb21-pins.json is missing or not JSON") from None
    if not isinstance(pins, dict):
        raise PhaseInfrastructure("pins", "tb21-pins.json is malformed")
    harbor, agent, env, python = (pins.get(k) for k in ("harbor", "autoenvscaling", "environment", "sandbox_python"))
    ok = (pins.get("format") == 1 and isinstance(harbor, dict) and harbor.get("version") == HARBOR_VERSION
          and HEX64.match(str(harbor.get("files_sha256"))) is not None and type(harbor.get("files")) is int
          and isinstance(agent, dict) and agent.get("pi_agent") == PI_AGENT_IMPORT
          and isinstance(agent.get("files"), dict) and bool(agent["files"])
          and all(HEX64.match(str(v)) for v in agent["files"].values())
          and isinstance(env, dict) and isinstance(env.get("files"), dict) and set(env["files"]) == set(ENV_FILES)
          and isinstance(python, dict) and HEX64.match(str(python.get("sha256"))) is not None)
    if not ok:
        raise PhaseInfrastructure("pins", "tb21-pins.json is malformed")
    return pins


# ---------------------------------------------------------------- the runner


@dataclass
class PhaseSpec:
    """What the Judge asks of the phase."""

    ids: tuple[str, ...]
    attempts: int
    variant: str = "agent"

    def describe(self) -> dict:
        digest = hashlib.sha256("\n".join(sorted(self.ids)).encode()).hexdigest()
        return {"benchmark": BENCHMARK, "items": len(self.ids), "ids_sha256": digest, "attempts": self.attempts,
                "variant": self.variant, "concurrency": CONCURRENCY, "order": "longest_cap_first",
                "max_retries": MAX_RETRIES, "agent": "autoenvscaling PiAgent" if self.variant == "agent" else "oracle"}


@dataclass
class PhaseSettings:
    """Paths and the environment of the runner (from the Judge's ``Paths``)."""

    tests: Path
    scratch: Path
    tb_python: str
    runner_script: Path | None = None
    base_env: Mapping[str, str] = field(default_factory=dict)
    model_url: str | None = None          # the round's vLLM server, http://127.0.0.1:<port>
    served_name: str | None = None
    poll_sec: float = 1.0
    deny_sha256: str | None = None        # tests only: another deny list digest
    pi_layer: str = PI_LAYER

    @property
    def assets(self) -> Path:
        return self.tests / "assets"

    @property
    def env_root(self) -> Path:
        return self.tests / ENV_DIR

    @property
    def runner(self) -> Path:
        return self.runner_script or self.tests / "tbrun.py"


# The runner's environment: the broker endpoint the harness bound and PATH,
# then a private HOME and the fixed values of run_runner.
RUNNER_ENV_FROM_HARNESS = ("PATH", "RSI_SANDBOX_SOCKET", "RSI_SANDBOX_TOKEN", "RSI_SANDBOX_PYTHONPATH")


def env_settings(trial: Trial, pin: Mapping[str, Any], *, model_url: str | None, blocked: Sequence[str],
                 records: Path, sid: str, pi_layer: str = PI_LAYER) -> dict:
    """The d153 environment's settings of one try (``EnvSettings`` keys):
    the phase shape, the task's network, the pinned image's ``Env`` and
    ``WorkingDir``, the denied whole hosts in ``/etc/hosts``, the 1200 s start
    budget, and in an agent trial the Pi layer and the relay in session mode
    to the phase's token proxy (``model_url``) under the try's session id."""
    agent = trial.variant == "agent"
    settings: dict[str, Any] = {
        "network": "task", "cpus": SHAPE["cpus"], "memory_mb": SHAPE["memory_mb"], "disk_mb": SHAPE["disk_mb"],
        "oversize": "refuse", "lifetime_sec": SETUP_TIMEOUT_SEC + trial.cap + 2 * STOP_GRACE_SEC + LIFETIME_MARGIN_SEC,
        "start_budget_sec": SETUP_TIMEOUT_SEC, "broker_threads": 384, "blocked_hosts": list(blocked),
        "records": str(records), "image_env": list(pin.get("env") or []),
        "pi_layer": pi_layer if agent else None}
    if isinstance(pin.get("workdir"), str) and pin["workdir"].startswith("/"):
        settings["image_workdir"] = pin["workdir"]
    if agent:
        if not model_url:
            raise PhaseInfrastructure("workload", "an agent trial needs the phase's model proxy")
        settings.update({"model_url": model_url, "relay_mode": "session", "relay_sid": sid})
    return settings


def runner_plan(spec: PhaseSpec, settings: PhaseSettings, tasks: Mapping[str, TaskInfo], staged: Mapping[str, Path],
                images: Mapping[str, Mapping[str, Any]], deny: DenyList, deadline: float, root: Path,
                session_ids: Mapping[str, Sequence[str]], proxy_url: str | None) -> dict:
    """The plan file ``tbrun.py`` reads."""
    trials = schedule(tasks, spec.ids, spec.attempts, spec.variant)
    rows = []
    for trial in trials:
        task = tasks[trial.task]
        sids = list(session_ids[trial.name])
        rows.append({"name": trial.name, "task": trial.task, "attempt": trial.attempt, "variant": trial.variant,
                     "task_dir": str(staged[trial.task]), "agent_sec": trial.agent_sec,
                     "verifier_sec": trial.verifier_sec, "build_sec": task.build_sec, "sessions": sids,
                     "environment": env_settings(trial, images[trial.task], model_url=proxy_url,
                                                 blocked=deny.whole_hosts, records=root / "sandboxes.jsonl",
                                                 sid=sids[0], pi_layer=settings.pi_layer)})
    agent = None
    if spec.variant == "agent":
        if not settings.served_name or not proxy_url:
            raise PhaseInfrastructure("workload", "an agent phase needs the served model")
        agent = {"import_path": PI_AGENT_IMPORT, "model_name": settings.served_name, "endpoint": dict(ENDPOINT),
                 "api_key_env": API_KEY_ENV, "setup_timeout_sec": SETUP_TIMEOUT_SEC}
    return {"format": FORMAT, "deadline": deadline, "concurrency": CONCURRENCY, "max_retries": MAX_RETRIES,
            "retry_wait": list(RETRY_WAIT), "start_planning_sec": START_PLANNING_SEC,
            "cancel_grace_sec": CANCEL_GRACE_SEC,
            "setup_timeout_sec": SETUP_TIMEOUT_SEC, "shape": dict(SHAPE), "variant": spec.variant, "agent": agent,
            "env_import": ENV_IMPORT, "env_root": str(settings.env_root), "tools_root": str(settings.tests),
            "pins": str(settings.assets / PINS_FILE), "trials_dir": str(root / "trials"),
            "results": str(root / "results.jsonl"), "summary": str(root / "runner.json"),
            "no_retry": sorted(NO_RETRY_EXCEPTIONS), "model_outcome": sorted(MODEL_OUTCOME_EXCEPTIONS),
            "trials": rows}


def run_runner(plan: Mapping[str, Any], settings: PhaseSettings, root: Path, *,
               clock: Callable[[], float] = time.time, sleep: Callable[[float], None] = time.sleep) -> dict:
    """Start ``tbrun.py`` in the Harbor venv on ``plan`` and wait for it,
    bounded by the deadline plus the runner's own grace; returns its summary.

    The runner ends every trial at the deadline itself (rows ``deadline``)
    and leaves within ``CANCEL_GRACE_SEC`` of it. A runner that exits
    nonzero before the deadline is a runner failure (``tb_runner``); one
    the Judge has to stop after ``STOP_GRACE_SEC`` past the deadline, or that
    exits nonzero after it, is scored from the rows it wrote (a trial
    without a row is ``not_run``, so it counts 0 and toward ``tb_missing``)."""
    plan_path = root / "plan.json"
    plan_path.write_text(json.dumps(plan, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    env = {k: settings.base_env[k] for k in RUNNER_ENV_FROM_HARNESS if settings.base_env.get(k)}
    env.setdefault("PATH", "/usr/bin:/bin")
    home = root / "home"
    home.mkdir(parents=True, exist_ok=True)
    env.update({"HOME": str(home), "PYTHONDONTWRITEBYTECODE": "1", "HF_HUB_OFFLINE": "1", "HARBOR_TELEMETRY": "0",
                "DO_NOT_TRACK": "1", API_KEY_ENV: API_KEY_VALUE})
    argv = [settings.tb_python, "-I", "-B", str(settings.runner), str(plan_path)]
    deadline = float(plan["deadline"])
    with open(root / "runner.log", "ab") as stream:
        proc = subprocess.Popen(argv, env=env, cwd=str(root), stdin=subprocess.DEVNULL, stdout=stream,
                                stderr=subprocess.STDOUT, start_new_session=True)
        limit = deadline + STOP_GRACE_SEC
        stopped = False
        try:
            while proc.poll() is None:
                if clock() >= limit:
                    _stop(proc)
                    stopped = True
                    break
                sleep(settings.poll_sec)
        except BaseException:
            # The Judge itself is stopping (its SIGTERM, an error): the runner's own
            # session must not outlive it, or its trials would hold sandboxes on.
            _stop(proc)
            raise
        ended = clock()
    summary: dict = {}
    summary_path = Path(plan["summary"])
    if summary_path.is_file():
        try:
            loaded = json.loads(summary_path.read_text(encoding="utf-8"))
            summary = loaded if isinstance(loaded, dict) else {}
        except ValueError:
            summary = {}
    summary["exit"] = proc.returncode
    summary["stopped_by_judge"] = stopped
    if summary.get("pins") == "failed":
        raise PhaseInfrastructure("pins", "Harbor, the Pi agent or the environment copy differ from tb21-pins.json")
    if proc.returncode != 0 and not stopped and ended < deadline:
        raise PhaseInfrastructure("tb_runner", f"the Terminal-Bench 2.1 runner exited {proc.returncode}")
    summary["partial"] = stopped or proc.returncode != 0
    return summary


def _stop(proc: subprocess.Popen) -> None:
    for sig, wait in ((signal.SIGTERM, STOP_GRACE_SEC), (signal.SIGKILL, 10.0)):
        try:
            os.killpg(proc.pid, sig)
        except ProcessLookupError:
            return
        try:
            proc.wait(timeout=wait)
            return
        except subprocess.TimeoutExpired:
            continue


def read_rows(path: Path, trials: Sequence[Trial], partial: bool = False) -> dict[str, dict]:
    """The runner's result rows by trial name; a planned trial without a row
    is ``not_run``; a row of no planned trial, a second row of a trial or an
    unknown outcome is Infrastructure. With ``partial`` (a runner stopped or
    failed after the deadline) a last line cut short by the stop is
    dropped, its trial ``not_run``."""
    planned = {t.name: t for t in trials}
    rows: dict[str, dict] = {}
    if Path(path).is_file():
        text = Path(path).read_text(encoding="utf-8", errors="replace")
        lines = text.splitlines()
        for number, line in enumerate(lines, 1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except ValueError:
                if partial and number == len(lines) and not text.endswith("\n"):
                    break
                raise PhaseInfrastructure("records", f"results.jsonl:{number} is not JSON") from None
            if not isinstance(row, dict) or row.get("name") not in planned:
                raise PhaseInfrastructure("records", "a result row names no planned trial")
            if row["name"] in rows:
                raise PhaseInfrastructure("records", "a trial has two result rows")
            if row.get("outcome") not in ROW_OUTCOMES:
                raise PhaseInfrastructure("records", "a result row has an unknown outcome")
            rows[row["name"]] = row
    for name in planned:
        rows.setdefault(name, {"name": name, "outcome": "not_run", "reward": None, "exception": None,
                               "retries": 0, "tries": []})
    return rows


def _reward(row: Mapping[str, Any]) -> float | None:
    value = row.get("reward")
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    if not 0.0 <= float(value) <= 1.0:
        raise PhaseInfrastructure("records", "a verifier reward lies outside [0, 1]")
    return float(value)


def _read_text(path: Any, limit: int = 64 << 20) -> str | None:
    if not isinstance(path, str) or not path:
        return None
    p = Path(path)
    try:
        if p.is_symlink() or not p.is_file() or p.stat().st_size > limit:
            return None
        return p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


@dataclass
class PhaseResult:
    records: list[dict]
    summary: dict
    scans: dict[str, dict]
    record: dict = field(default_factory=dict)          # the operator record (no public line reads it)
    tag_log: Path | None = None                         # the token proxy's ledger tags (agent phases)
    sandboxes: Path | None = None                       # the environment's event records


def tag_calls(tag_log: Path | None) -> dict[str, int]:
    """Model calls per session from the token proxy's tag log (written before each call is sent)."""
    out: dict[str, int] = {}
    if tag_log is None or not Path(tag_log).is_file():
        return out
    for line in Path(tag_log).read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            tag = json.loads(line)
        except ValueError:
            continue
        if isinstance(tag, dict) and isinstance(tag.get("sid"), str):
            out[tag["sid"]] = out.get(tag["sid"], 0) + 1
    return out


def _agent_error(row: Mapping[str, Any], exception: str | None, evidence: Evidence | None) -> bool:
    """A nonzero Pi exit of the last try (``AGENT_EXIT_EXCEPTION`` itself,
    none of AutoEnvScaling's API or network subclasses) while the proxy
    answered every model call of that try with 200: the agent's own
    outcome, not the stack's."""
    return (exception == AGENT_EXIT_EXCEPTION and row.get("outcome") == "infra_error" and evidence is not None
            and evidence.ok and evidence.requests > 0 and len(evidence.statuses) == evidence.requests
            and all(status == 200 for status in evidence.statuses))


def build_records(trials: Sequence[Trial], rows: Mapping[str, Mapping[str, Any]], tasks: Mapping[str, TaskInfo],
                  deny: DenyList | None, prints: Mapping[str, Fingerprint | None],
                  session_ids: Mapping[str, Sequence[str]] | None = None, *, evidence_dir: Path | None = None,
                  calls: Mapping[str, int] | None = None) -> PhaseResult:
    """Evaluator trial records of the phase: one per planned trial; reward
    0 for an attempt without a reward (``infrastructure``, or
    ``agent_error`` when its Pi exited nonzero with every model call
    answered) or with a denied request (``denied``). The deny rule reads
    the proxy's evidence of every try of an agent attempt
    (``evidence_dir``/<sid>.jsonl, ``calls`` from the tag log); a rewarded
    attempt whose evidence is not readable scores 0 as unscanned.
    ``sessions`` lists the session ids of the trial's possible tries (an
    unused one has no tokens); the Judge sets ``tokens`` from the engine
    ledger."""
    records: list[dict] = []
    scans: dict[str, dict] = {}
    counts = {"scored": 0, "missing": 0, "agent_error": 0, "denied": 0, "unscanned": 0, "unscanned_unrewarded": 0,
              "retries": 0, "mentions": 0, "hosts_file": 0, "deadline": 0, "not_run": 0, "verifier_broken": 0}
    exceptions: dict[str, int] = {}
    calls = calls or {}

    def evidence_of(sid: str) -> Evidence:
        if evidence_dir is None:
            return Evidence(ok=calls.get(sid, 0) <= 0)
        return read_evidence(Path(evidence_dir) / f"{sid}.jsonl", calls.get(sid, 0))

    for trial in trials:
        row = rows[trial.name]
        reward = _reward(row) if row.get("outcome") == "scored" else None
        raw_exception = row.get("exception")
        exception = raw_exception if isinstance(raw_exception, str) else None
        counts["retries"] += int(row.get("retries") or 0)
        for tried in row.get("tries") or []:
            if isinstance(tried, str):
                exceptions[tried] = exceptions.get(tried, 0) + 1
        if exception is not None:
            exceptions[exception] = exceptions.get(exception, 0) + 1
        outcome = row.get("outcome")
        if outcome in ("deadline", "not_run", "verifier_broken"):
            counts[str(outcome)] += 1
        sids = list((session_ids or {}).get(trial.name) or [])
        agent = trial.variant == "agent" and deny is not None
        category: str | None
        if reward is None:
            used = int(row.get("retries") or 0)
            last = evidence_of(sids[used]) if agent and used < len(sids) else None
            if agent and _agent_error(row, exception, last):
                category = AGENT_ERROR
                counts["agent_error"] += 1
            else:
                category = INFRASTRUCTURE
                counts["missing"] += 1
        else:
            category = CATEGORY.get(exception) if exception is not None else None
            if agent:
                scan = scan_evidence([evidence_of(sid) for sid in sids], trial.task, deny, prints.get(trial.task))
                transcript = _read_text(row.get("transcript"))
                scan.transcript_turns = transcript_turns(transcript)
                if scan.readable and transcript is not None:
                    # The Pi transcript can only add: the output of a last command that no later call
                    # carried to the model; the agent can erase it, never what the proxy recorded.
                    for hit in scan_session(transcript, trial.task, deny, prints.get(trial.task)).requests:
                        if hit not in scan.requests:
                            scan.requests.append({**hit, "source": "transcript"})
                scans[trial.name] = scan.summary()
                counts["mentions"] += len(scan.mentions)
                counts["hosts_file"] += scan.hosts_file
                if scan.denied:
                    counts["denied"] += 1
                    reward, category = 0.0, DENIED
                elif not scan.readable and reward > 0:
                    counts["unscanned"] += 1
                    counts["missing"] += 1
                    reward, category = 0.0, INFRASTRUCTURE
                elif not scan.readable:
                    counts["unscanned_unrewarded"] += 1
            if category not in (DENIED, INFRASTRUCTURE):
                counts["scored"] += 1
        task = tasks[trial.task]
        record = {"benchmark": BENCHMARK, "item": trial.task, "repeat": trial.attempt,
                  "reward": float(reward) if reward is not None else 0.0, "error_category": category,
                  "session": None, "sessions": sids, "tokens": 0, "group": task.category,
                  "difficulty": task.difficulty,
                  "seconds": float(row["seconds"]) if isinstance(row.get("seconds"), (int, float)) else None}
        if trial.variant != "agent":
            record["variant"] = trial.variant
        records.append(record)
    summary = {"counts": counts, "exceptions": dict(sorted(exceptions.items())), "trials": len(trials),
               "deny_sha256": deny.sha256 if deny else None}
    return PhaseResult(records=records, summary=summary, scans=scans)


def verifier_hosts(rows: Mapping[str, Mapping[str, Any]]) -> dict[str, list[str]]:
    """The hosts each gate trial's verifier output names (best effort: the
    hosts a verifier reaches, which the deny list must never hold)."""
    out: dict[str, list[str]] = {}
    for row in rows.values():
        text = _read_text(row.get("verifier_stdout"), 8 << 20) or ""
        hosts = sorted({h for h, _, _ in _targets(" ".join(_URL_RE.findall(text)))})
        out[str(row.get("task") or row.get("name"))] = hosts
    return dict(sorted(out.items()))


def env_counts(path: Path | None) -> dict[str, int]:
    """Sandboxes the phase started, as the evaluator's ``env_counts`` keys
    (``tb/<agent|verify>/<network>``), from the environment's records."""
    out: dict[str, int] = {}
    if path is None or not Path(path).is_file():
        return out
    for line in Path(path).read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict) or event.get("kind") != "start":
            continue
        phase = "verify" if event.get("role") == "verifier" else "agent"
        network = event.get("network") if event.get("network") in ("none", "public") else "public"
        key = f"{BENCHMARK}/{phase}/{network}"
        out[key] = out.get(key, 0) + 1
    return dict(sorted(out.items()))


def run_phase(spec: PhaseSpec, settings: PhaseSettings, *, images: Mapping[str, Mapping[str, Any]],
              started: float, clock: Callable[[], float] = time.time,
              sleep: Callable[[float], None] = time.sleep, proxy_factory: Callable[..., Any] | None = None
              ) -> PhaseResult:
    """Stage, run and read one phase; returns the records, the summary and
    the operator record. An agent phase runs the token proxy for its
    duration (``proxy_factory`` builds it; ``tbproxy.TokenProxy`` by default)."""
    assets = settings.assets
    tasks = read_tasks(assets / "harbor" / TAR)
    if len(tasks) != TASK_COUNT:
        raise PhaseInfrastructure("workload", f"the vendored tar holds {len(tasks)} tasks, not {TASK_COUNT}")
    deny = load_deny(assets, settings.deny_sha256)
    load_pins(assets)
    root = settings.scratch / f"tb21-{spec.variant}"
    staged = stage_tasks(assets / "harbor" / TAR, spec.ids, images, root / "tasks", spec.variant)
    deadline = round_deadline(started)
    trials = schedule(tasks, spec.ids, spec.attempts, spec.variant)
    session_ids = sessions(trials)
    proxy = None
    tag_log = None
    if spec.variant == "agent":
        if not settings.model_url:
            raise PhaseInfrastructure("workload", "an agent phase needs the round's model server")
        if proxy_factory is None:
            import tbproxy

            proxy_factory = tbproxy.TokenProxy
        tag_log = root / "ledger-tag.jsonl"
        evidence_dir = root / EVIDENCE_DIR
        evidence_dir.mkdir(parents=True, exist_ok=False)
        proxy = proxy_factory(settings.model_url, tag_log, [s for ids in session_ids.values() for s in ids],
                              evidence_dir=evidence_dir)
        proxy_url = proxy.start()
    else:
        proxy_url = evidence_dir = None
    try:
        plan = runner_plan(spec, settings, tasks, staged, images, deny, deadline, root, session_ids, proxy_url)
        runner = run_runner(plan, settings, root, clock=clock, sleep=sleep)
    finally:
        if proxy is not None:
            proxy.stop()
    rows = read_rows(Path(plan["results"]), trials, partial=bool(runner.get("partial")))
    prints = fingerprints(assets / "harbor" / TAR, spec.ids) if spec.variant == "agent" else {}
    result = build_records(trials, rows, tasks, deny if spec.variant == "agent" else None, prints, session_ids,
                           evidence_dir=evidence_dir, calls=tag_calls(tag_log))
    result.tag_log, result.sandboxes = tag_log, root / "sandboxes.jsonl"
    missing = result.summary["counts"]["missing"]
    if missing > MAX_MISSING_SHARE * len(trials):
        raise PhaseInfrastructure("tb_missing", f"{missing} of {len(trials)} Terminal-Bench 2.1 attempts have no "
                                                "reward; the phase is not a measurement")
    record = {"format": FORMAT, "phase": spec.describe(), "deadline": deadline, "runner": runner,
              "summary": result.summary, "bounds": phase_bounds(trials), "env_counts": env_counts(result.sandboxes),
              "proxy": dict(proxy.counts) if proxy is not None and isinstance(getattr(proxy, "counts", None), dict)
              else None,
              "scans": {name: scan for name, scan in result.scans.items() if scan["requests"] or not scan["readable"]
                        or scan["mentions"] or scan["hosts_file"]},
              "rows": {name: {k: row.get(k) for k in ("outcome", "reward", "exception", "retries", "tries",
                                                      "output_tokens", "seconds")}
                       for name, row in rows.items()}}
    if spec.variant != "agent":
        record["verifier_hosts"] = verifier_hosts(rows)
    result.record = record
    return result


def assign_tokens(records: Sequence[dict], sessions_tokens: Mapping[str, int],
                  tb_sessions: Iterable[str]) -> dict[str, int]:
    """Set each record's ``tokens`` to the ledger tokens of its tries'
    sessions; every Terminal-Bench 2.1 session of the ledger must belong to
    a record (the proxy tags planned sessions only). Returns the totals."""
    owned: dict[str, int] = {}
    for index, record in enumerate(records):
        for sid in record.get("sessions") or []:
            if sid in owned:
                raise PhaseInfrastructure("ledger", "a Terminal-Bench 2.1 session belongs to two trials")
            owned[sid] = index
    for sid in tb_sessions:
        if sid not in owned:
            raise PhaseInfrastructure("ledger", "the ledger holds a Terminal-Bench 2.1 session of no trial's try")
    total = 0
    for record in records:
        tokens = sum(int(sessions_tokens.get(sid, 0)) for sid in record.get("sessions") or [])
        record["tokens"] = tokens
        total += tokens
    return {"tokens": total, "sessions": len(owned)}


def public_counts(summary: Mapping[str, Any]) -> dict[str, int]:
    """The counts the feedback publishes (no item names)."""
    c = summary["counts"]
    return {"denied": int(c["denied"]), "missing": int(c["missing"]), "agent_error": int(c["agent_error"]),
            "unscanned": int(c["unscanned"]),
            "retries": int(c["retries"]), "mentions": int(c["mentions"]), "hosts_file": int(c["hosts_file"])}


def remove_tree(path: Path) -> None:
    shutil.rmtree(path, ignore_errors=True)
