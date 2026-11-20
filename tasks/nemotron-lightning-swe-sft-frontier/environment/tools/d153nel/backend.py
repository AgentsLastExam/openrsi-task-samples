"""NeMo Evaluator sandbox backend on the RSI v2 sandbox client (interface I1).

``RsiSandboxManager`` is a ``nemo_evaluator.sandbox.manager.SandboxManager``
(NEL ``230c8411``) whose sandboxes are E2B environments of the harness
broker, reached only through the public client API. ``RsiSandbox``
implements NEL's ``Sandbox`` protocol (``sandbox/base.py:137-187``) with the
semantics of the reference ECS Fargate exec server (``sandbox/ecs_fargate.py``),
so NEL's own lifecycles, Harbor adapter, verifier and solvers run unchanged
(DESIGN_v3 2.6, 5.3, 5.4, 6.3).

What a sandbox does (DESIGN_v3 2.6):

* Phase: a spec whose env carries ``HARBOR_TASK_DIR`` is an agent sandbox,
  one without it is a verify sandbox (``environments/harbor.py:907-924``).
* Image: the task's pin in ``images.json`` (``pins.py``); the two derived
  qemu tasks are refused while their pins are null. Pulls are reference
  counted per image: one handle serves every sandbox of that image and is
  released after the last one ends (gap B1), after a short linger so the
  verify sandbox of the same trial reuses the agent sandbox's handle. A
  pull refused at the job cap (gap B2) or at the handle cap waits for room.
* Network guard (mode aware, DESIGN_v3 2.3 item 9 as revised): a SWE-V
  agent sandbox is always ``none``; a SWE-V verify sandbox is ``none``
  unless the round is ``gate-swe-online`` or the instance is on the frozen
  public verify list, which must be a subset of the approved set
  (``network-grade-allowed.json``); TB2.1 sandboxes use the configured
  network (``public`` by decision 2).
* Shape: 4 vCPU, 8192 MiB, 20 GB disk, env lifetime 14400 s (the reference
  task watchdog, ``ecs_fargate.py:179,625-645``), one service, keepalive
  command, user root.
* SWE-V sandboxes: ``/opt/miniconda3/bin/python3.11`` is checked in every
  sandbox (V3-OC-10); a sandbox without it fails as Infrastructure. Layers
  (WP4, ``layers.py``) are applied and return the login environment; verify
  sandboxes get the loopback package mirror (WP5; a ``public`` verify
  sandbox without its GitHub raw proxy and CA variables) and agent
  sandboxes the model only relay (WP3). Work's dev verify (mode ``dev``
  only, ``web_replay_dir``) also gets the recorded web replay of an
  instance whose official tests reach public hosts (decision 13): the
  mirror module names the replay server, which is started beside
  ``pymirrord``.
* Exec: the command string is built exactly as ``EcsFargateSandbox.exec``
  builds it (``ecs_fargate.py:1384-1410``) and run as
  ``/usr/bin/env -i <login env> <bash> -c <command>``: the process sees
  exactly the environment the reference exec server inherited from the
  container's ``sh -lc`` start (captured once per sandbox, without broker
  or E2B variables, plus the ``TB_EXEC_PORT`` and ``TB_EXEC_BIND``
  assignments the reference start puts on the exec server), and ``<bash>``
  is what ``shutil.which("bash")`` found there (``/bin/sh`` when absent, as
  ``subprocess.run(executable=None)``). stdout and stderr stay separate. A
  broker timeout (state ``timed_out``, exit 143 after TERM to the process
  group) is reported as the exec server's ``rc 124, stdout "", stderr
  "timed out after {t}s"``. A command whose argv plus environment exceeds
  the broker's 64 KiB cap, whose JSON request would pass the client's
  128 KiB control limit, or which carries bytes the broker's UTF-8 argv
  cannot hold, is staged as a file and handed to the same ``bash -c`` by a
  small ``sh`` wrapper. What the exec server refuses before running
  anything is answered as it answers: an empty command raises its HTTP 400
  error, and a command with a NUL, one Python cannot encode, or one the
  kernel would refuse (one argument of 128 KiB or more) gets ``rc -1`` and
  the exception text.
* CPU count: a sandbox's ``nproc`` and ``os.cpu_count()`` read the host's
  CPUs (48 in a 4 vCPU Daytona sandbox), so OpenMP, ``pytest -n auto`` and
  Python's own pools would start a worker per host CPU. The login capture
  (or, after the layers, the bash lookup) also reads the cgroup CPU limit
  (v2 ``cpu.max``, else the v1 CFS quota) and ``nproc``, as the d153 Harbor
  environment's probe does (``d153rl/harbor_env.py``); the smallest of
  those and the shape's CPUs is exported as ``OMP_NUM_THREADS``,
  ``PYTHON_CPU_COUNT`` and ``PYTEST_XDIST_AUTO_NUM_WORKERS`` in the login
  environment of every exec, below the image's own values of them.
* Errors: broker failures inside an exec raise an exception whose type name
  is ``ConnectionError`` (what the reference exec client raises, and what
  ``solvers/harbor.py`` classifies as infrastructure by name) and which is
  also an ``InfraError`` (retried by the eval loop); failures in ``start``
  raise ``InfraError``.
* Records: per sandbox events in ``records_dir/sandboxes.jsonl`` (task,
  phase, network, env id, seconds), faults in ``records_dir/faults.jsonl``
  (I1), and counters in ``records_dir/backend-<pid>.json`` at shutdown,
  including env counts per (benchmark, phase, network).

The NEL manager hooks that would shell out with a ``docker`` backend
(``_ensure_pulled``, ``pre_pull``, ``provision``, ``_sync_cleanup``,
``_signal_handler``, ``get_transfer_strategy``) are overridden (review R5);
no manager path starts a subprocess.

Work copy only (decision 38, readiness C14). This file is the Judge's
``tests/d153nel/backend.py`` (sha256 ``JUDGE_BACKEND_SHA256``) plus what
Work's outside SWE rollouts (``rollouts.py run``) need to run any image;
``setup/static_check.py`` checks that pin, and every other file of the two
library copies stays byte equal. Everything added is driven by the
optional ``work`` block of the config, which only a Work SWE config (mode
``dev``) may carry; without it the backend behaves exactly as the Judge's:

* ``work.sandbox_python``: a sandbox whose image has no runnable
  ``/opt/miniconda3/bin/python3.11`` gets the pinned standalone CPython
  3.11 (``bootstrap.json`` ``sandbox_python``, checked by sha256 before the
  first upload) unpacked at ``/opt/d153/python311``, outside every conda
  env and the repository, and relayd, pymirrord and the readiness probes
  run on it. Without the block such a sandbox fails as before (V3-OC-10).
* ``work.tasks[<instance id>]``: ``pre_agent`` and ``pre_verify``, shell
  commands run in that order after the runtime layers, in the login
  environment and the work directory, before NeMo Evaluator records the
  base commit (the task state of a SWE-smith instance, for example); a
  command that fails ends the start as infrastructure with its stderr.
  ``agent_runtime`` ``isolated`` replays the agent layer without touching
  the image's own interpreters: the shim's install of uv and CPython 3.13
  runs whatever the image's ``python3`` is, its two relinks
  (``/opt/miniconda3/bin/python3``, ``/usr/local/bin/python3``) are left
  out of the replay and of the manifest check, and the agent venv's
  ``python3`` points at the installed CPython 3.13 itself. With
  ``tolerate_image_files`` the manifest check of each layer also expects
  what the image itself already holds under the layer's roots (listed
  before the first layer); every file a layer writes is still checked.
  A sandbox on the bundled CPython relinks the agent layer's standard
  library bytecode with it after the setup (those files carry no sha256 in
  the manifest).
"""

from __future__ import annotations

import asyncio
import base64
import builtins
import hashlib
import importlib
import inspect
import io
import json
import logging
import math
import os
import shlex
import tarfile
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field, fields
from pathlib import Path, PurePosixPath
from typing import Any, Mapping
from urllib.parse import urlparse

from nemo_evaluator.config.sandboxes import DEFAULT_EXEC_SERVER_PORT
from nemo_evaluator.errors import InfraError
from nemo_evaluator.sandbox.base import ExecResult, OutsideEndpoint, SandboxSpec
from nemo_evaluator.sandbox.manager import SandboxManager

try:  # the package layout (d153nel.backend) and a flat copy both work
    from .broker import COMMAND_CAP, MIB, AsyncBroker, BrokerError, tar_single_file
    from .pins import Pin, PinError, PinTable
except ImportError:  # pragma: no cover (flat import of the byte copy)
    from broker import COMMAND_CAP, MIB, AsyncBroker, BrokerError, tar_single_file  # type: ignore
    from pins import Pin, PinError, PinTable  # type: ignore

logger = logging.getLogger("d153nel.backend")

SERVICE = "main"
KEEPALIVE = ["sleep", "infinity"]
PY311 = "/opt/miniconda3/bin/python3.11"
D153_DIR = "/opt/d153"
RUN_DIR = f"{D153_DIR}/run"
MIRROR_ROOT = f"{D153_DIR}/mirror"
ENV_BIN = "/usr/bin/env"
# Linux MAX_ARG_STRLEN on x86_64 (32 pages): the longest single argument
# execve accepts, including its NUL.
ARG_STRLEN_MAX = 32 * 4096
MODES = ("score", "released", "control", "final", "gate-swe", "gate-swe-online",
         "gate-tb21", "probe", "smoke", "dev")
NETWORKS = ("none", "public")
_START = b"\x01D153S\x01"
_BASH = b"\x01D153B\x01"
# The reference container ends its ``sh -lc`` start with
# ``TB_EXEC_PORT=<port> TB_EXEC_BIND=127.0.0.1 exec python3 /tmp/_exec_server.py``
# (``ecs_fargate.py:1716-1742``; the port is NEL's default 19542, which the
# reference Terraform also writes). Both assignments reach the exec server's
# environment and so every command it runs; they are added to the captured
# login environment of every sandbox.
EXEC_SERVER_ENV = {"TB_EXEC_PORT": str(DEFAULT_EXEC_SERVER_PORT), "TB_EXEC_BIND": "127.0.0.1"}
# The client's control request limit (``sandbox_client.py:33``): an exec's
# JSON metadata, argv included, with every non ASCII character escaped.
CONTROL_CAP = 128 * 1024
CONTROL_MARGIN = 4096
_CPU = b"\x01D153C\x01"
CPU_VARS = ("OMP_NUM_THREADS", "PYTHON_CPU_COUNT", "PYTEST_XDIST_AUTO_NUM_WORKERS")
# The CPU facts (the d153 Harbor environment's probe, d153rl/harbor_env.py):
# the cgroup v2 limit, else the v1 CFS quota and period, and nproc without
# the OpenMP variables GNU nproc honors; one marked line each, so nothing a
# profile script prints is taken for them.
CPU_FACTS = (
    'if [ -r /sys/fs/cgroup/cpu.max ]; then printf "\\001D153C\\001cpu.max=%s\\n" "$(cat /sys/fs/cgroup/cpu.max)"; fi; '
    'if [ -r /sys/fs/cgroup/cpu/cpu.cfs_quota_us ]; then printf "\\001D153C\\001cfs=%s %s\\n" '
    '"$(cat /sys/fs/cgroup/cpu/cpu.cfs_quota_us)" "$(cat /sys/fs/cgroup/cpu/cpu.cfs_period_us 2>/dev/null)"; fi; '
    'printf "\\001D153C\\001nproc=%s\\n" '
    '"$(env -u OMP_NUM_THREADS -u OMP_THREAD_LIMIT nproc 2>/dev/null || getconf _NPROCESSORS_ONLN 2>/dev/null)"; '
)
# Login environment capture: the ``shutil.which("bash")`` answer for the
# login PATH, then what ``sh -lc`` hands to a program it ``exec``s, as the
# reference start ``exec``s the exec server (a bash ``sh`` lowers SHLVL on
# ``exec``, dash leaves it). The ``sh`` here is the same login shell the
# reference container started with; the markers skip anything a profile
# script prints.
CAPTURE_SCRIPT = CPU_FACTS + (
    'IFS=:; for d in $PATH; do [ -n "$d" ] || continue; '
    'if [ -f "$d/bash" ] && [ -x "$d/bash" ]; then printf "\\001D153B\\001%s" "$d/bash"; break; fi; done; '
    'printf "\\001D153S\\001"; exec cat /proc/self/environ'
)
WHICH_BASH = (
    'IFS=:; for d in $PATH; do [ -n "$d" ] || continue; '
    'if [ -f "$d/bash" ] && [ -x "$d/bash" ]; then printf %s "$d/bash"; break; fi; done'
)
# The bash lookup after the layers, then the CPU facts.
WHICH_BASH_CPUS = WHICH_BASH + "; unset IFS; " + CPU_FACTS
# A staged command: read it back byte for byte (trailing newlines kept),
# remove the file, then exec the same ``<bash> -c <command>`` argv the
# reference ran. ``$1`` is the file, ``$2`` the shell.
STAGED_WRAPPER = 'c=$(cat "$1"; printf x); rm -f "$1"; exec "$2" -c "${c%x}"'
PY311_CHECK = "import sys; print('%d.%d' % sys.version_info[:2])"
# Variables that E2B's template provisioning exports from profile files it
# writes into every image (``/etc/profile.d/shell.sh``, ``prompt.sh`` and a
# line appended to ``/etc/profile``; checked against the original
# django-12050 image, whose ``/etc/profile`` has neither). The reference
# container's login shell never saw them, so the captured environment drops
# them when they carry exactly E2B's value and neither the image config nor
# the container environment sets them (D3; the profile files themselves
# stay, so a login shell started inside the sandbox still sees them).
E2B_PROFILE_VARS = {"SHELL": "/bin/bash", "PS1": "\\w $ "}

# Work copy only (see the module docstring). The Judge copy this file extends.
JUDGE_BACKEND_SHA256 = "d714c5a0bf6c7511abd4447127a63d33fdf337291ac46535df638b1989667f97"
WORK_FORMAT = 1
WORK_PYTHON_DIR = f"{D153_DIR}/python311"
WORK_PYTHON = f"{WORK_PYTHON_DIR}/bin/python3.11"
WORK_RUNTIMES = ("reference", "isolated")
WORK_TASK_KEYS = ("pre_agent", "pre_verify", "agent_runtime", "tolerate_image_files")
WORK_STEP_TIMEOUT = 900
# The agent layer's shim (layers.json l_agent recipe): the version test and
# the relink of ``/usr/local/bin/python3`` that the isolated runtime leaves
# out, and the relinked paths it drops from the manifest check.
SHIM_TEST = ("if python3 -c 'import sys; exit(0 if sys.version_info >= (3,12) else 1)' 2>/dev/null; then   "
             "echo 'System python3 is >=3.12, no shim needed'; else   OLD_PY3=$(which python3 2>/dev/null || echo '') &&")
SHIM_TEST_ISOLATED = "if false; then :; else   OLD_PY3='' &&"
SHIM_USR_LOCAL = 'ln -sf "$UV_PY" /usr/local/bin/python3 &&'
RELINKED_PYTHONS = ("/opt/miniconda3/bin/python3", "/usr/local/bin/python3")
AGENT_VENV_PYTHON = "/opt/openhands-sdk-venv/bin/python3"
# What the image holds under the layer roots, in the format of the layer
# check (layers.py FIND_PRINTF): one ``find`` per existing root.
IMAGE_LISTING = (
    'for r in "$@"; do if [ -e "$r" ] || [ -L "$r" ]; then find "$r" '
    "\\( -type d -printf 'd %m - %p\\n' \\) -o \\( -type l -printf 'l %m - %p -> %l\\n' \\) "
    "-o \\( -type f -printf 'f %m %s %p\\n' \\) -o -printf '%y %m - %p\\n' || exit 1; fi; done"
)


# Errors.


class SandboxInfraError(InfraError):
    """A sandbox could not be provisioned (retried by NEL's eval loop; an
    exhausted retry becomes an ``infra_error`` record that ``--resume``
    reruns)."""


class _ExecConnectionError(InfraError, builtins.ConnectionError):
    """The broker lost an exec or the sandbox ended under it."""


# The reference exec client raises the builtin ConnectionError after its
# retries (``ecs_fargate.py:927``); ``solvers/harbor.py:49-64`` matches agent
# errors by type name. Same name, and also an InfraError for the eval loop.
_ExecConnectionError.__name__ = "ConnectionError"
_ExecConnectionError.__qualname__ = "ConnectionError"
SandboxConnectionError = _ExecConnectionError


# Command string.


def ecs_shell_command(command: str, cwd: str | None = None, env: Mapping[str, str] | None = None,
                      user: str | int | None = None) -> str:
    """``EcsFargateSandbox.exec`` (NEL ``sandbox/ecs_fargate.py:1384-1410``):
    unquoted ``export``, then ``cd``, then ``su`` for a user."""
    shell_cmd = command
    if env:
        exports = " ".join(f"{k}={v}" for k, v in env.items())
        shell_cmd = f"export {exports} && {shell_cmd}"
    if cwd:
        shell_cmd = f"cd {cwd} && {shell_cmd}"
    if user is not None:
        if isinstance(user, int):
            shell_cmd = f'su -s /bin/bash "$(getent passwd {user} | cut -d: -f1)" -c {shlex.quote(shell_cmd)}'
        else:
            shell_cmd = f"su -s /bin/bash {shlex.quote(str(user))} -c {shlex.quote(shell_cmd)}"
    return shell_cmd


def argv_bytes(argv: list[str], env: Mapping[str, str] | None = None) -> int:
    """The broker's count (``sandbox_exec.py:176-183``): argv bytes plus key
    and value bytes."""
    return sum(len(a.encode("utf-8", "surrogateescape")) for a in argv) + sum(
        len(k.encode()) + len(v.encode()) for k, v in (env or {}).items())


def control_bytes(argv: list[str]) -> int:
    """The argv's share of the client's JSON control request
    (``json.dumps`` with ASCII escapes, ``sandbox_client.py:645-646``)."""
    return len(json.dumps(list(argv), separators=(",", ":")))


def _strict_utf8(text: str) -> bool:
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def resolve_endpoint(url: str) -> str:
    """The reference route rewrite (``ecs_fargate.py:197-232``): same scheme
    and path, host ``127.0.0.1`` on the endpoint's own port (the reverse
    tunnel prefers the target port, ``:331-336``)."""
    parsed = urlparse(url)
    if not parsed.hostname:
        raise ValueError(f"cannot resolve hostname from OutsideEndpoint: {url}")
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    return parsed._replace(scheme=parsed.scheme or "http", netloc=f"127.0.0.1:{port}").geturl()


# Configuration.


@dataclass(frozen=True)
class BackendConfig:
    """``D153_SANDBOX_CONFIG`` (I1 keys, plus the mode for the network guard
    and a few optional operational knobs with fixed defaults)."""

    benchmark: str
    relay: bool
    agent_network: str
    verify_network_default: str
    pins_path: str
    records_dir: str
    public_verify_ids: tuple[str, ...] = ()
    lifetime_sec: float = 14400
    cpus: float = 4
    memory_mb: int = 8192
    layers_dir: str | None = None
    mirror_dir: str | None = None
    thread_pool: int = 128
    mode: str = "score"
    network_allowed_path: str | None = None
    network_grade_path: str | None = None
    # 10 GiB, the Daytona organization's per sandbox ceiling (decision 2 of
    # V3_PLAN.md): Daytona runs any larger request at 10 GiB silently.
    disk_mb: int = 10240
    online_verify_env: Mapping[str, str] = field(default_factory=dict)
    handle_linger_sec: float = 600.0
    quota_wait_sec: float = 3600.0
    start_attempts: int = 3
    mirror_port: int = 24690
    relay_ready_sec: float = 120.0
    download_max_bytes: int = 1024 * MIB
    web_replay_dir: str | None = None
    work: Mapping[str, Any] = field(default_factory=dict)  # Work copy only (module docstring)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "BackendConfig":
        if not isinstance(data, Mapping):
            raise ValueError("backend config must be a JSON object")
        known = {f.name for f in fields(cls)}
        unknown = sorted(set(data) - known)
        if unknown:
            raise ValueError(f"unknown backend config keys: {unknown}")
        values = dict(data)
        values["public_verify_ids"] = tuple(values.get("public_verify_ids") or ())
        values["online_verify_env"] = dict(values.get("online_verify_env") or {})
        values["work"] = dict(values.get("work") or {})
        try:
            config = cls(**values)
        except TypeError as error:
            raise ValueError(f"backend config: {error}") from error
        config.validate()
        return config

    @classmethod
    def from_json(cls, path: str | os.PathLike) -> "BackendConfig":
        with open(path, encoding="utf-8") as stream:
            return cls.from_dict(json.load(stream))

    def validate(self) -> None:
        def need(ok: bool, message: str) -> None:
            if not ok:
                raise ValueError(f"backend config: {message}")

        need(self.benchmark in ("swe", "tb"), f"benchmark {self.benchmark!r} is not swe or tb")
        need(isinstance(self.relay, bool), "relay must be a boolean")
        need(self.agent_network in NETWORKS, f"agent_network {self.agent_network!r}")
        need(self.verify_network_default in NETWORKS, f"verify_network_default {self.verify_network_default!r}")
        need(self.mode in MODES, f"unknown mode {self.mode!r}")
        need(isinstance(self.pins_path, str) and self.pins_path, "pins_path is required")
        need(isinstance(self.records_dir, str) and self.records_dir, "records_dir is required")
        ids = self.public_verify_ids
        need(all(isinstance(i, str) and i for i in ids) and len(set(ids)) == len(ids),
             "public_verify_ids must be unique nonempty strings")
        for name in ("lifetime_sec", "cpus", "memory_mb", "disk_mb", "thread_pool", "quota_wait_sec",
                     "start_attempts", "mirror_port", "download_max_bytes", "relay_ready_sec"):
            value = getattr(self, name)
            need(isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0,
                 f"{name} must be positive")
        need(self.handle_linger_sec >= 0, "handle_linger_sec must not be negative")
        need(all(isinstance(k, str) and isinstance(v, str) for k, v in self.online_verify_env.items()),
             "online_verify_env must map strings to strings")
        if self.benchmark == "swe":
            # Red line: SWE-V sandboxes reach only the model endpoint.
            need(self.agent_network == "none", "a SWE-V agent sandbox is never public")
            need(self.verify_network_default == "none", "SWE-V verify sandboxes default to none")
            if ids or self.network_grade_path:
                need(bool(self.network_allowed_path),
                     "a public verify list needs network_allowed_path (the approved set)")
        else:
            need(not self.relay, "the relay is for SWE-V agent sandboxes only")
            need(not ids and not self.network_grade_path, "a public verify list is for SWE-V instances")
            need(self.mode not in ("gate-swe", "gate-swe-online"), f"mode {self.mode} is a SWE-V gate")
        if self.mode == "gate-swe-online":
            need(not self.relay, "gate-swe-online runs no model, so no relay")
        else:
            need(not self.online_verify_env, "online_verify_env applies to gate-swe-online only")
        if self.web_replay_dir is not None:
            # The Judge never replays: its verify of these instances is the
            # official public one (decision 13).
            need(isinstance(self.web_replay_dir, str) and bool(self.web_replay_dir), "web_replay_dir must be a path")
            need(self.benchmark == "swe" and self.mode == "dev", "web_replay_dir is for Work's SWE-V dev verify only")
            need(self.mirror_dir is not None, "web_replay_dir needs mirror_dir")
        if self.work:
            need(self.benchmark == "swe" and self.mode == "dev", "work is for Work's SWE runs (mode dev) only")
            for problem in work_problems(self.work):
                need(False, f"work: {problem}")

    def to_dict(self) -> dict:
        out = {f.name: getattr(self, f.name) for f in fields(self)}
        out["public_verify_ids"] = list(self.public_verify_ids)
        out["online_verify_env"] = dict(self.online_verify_env)
        out["work"] = json.loads(json.dumps(self.work))
        return out


def work_problems(work: Mapping[str, Any]) -> list[str]:
    """What is wrong with a ``work`` block (Work copy only); empty when it is valid."""
    problems = []
    unknown = sorted(set(work) - {"format", "sandbox_python", "tasks"})
    if unknown:
        problems.append(f"unknown keys {unknown}")
    if work.get("format") != WORK_FORMAT:
        problems.append(f"format must be {WORK_FORMAT}")
    python = work.get("sandbox_python")
    if python is not None:
        if (not isinstance(python, Mapping) or set(python) != {"path", "sha256", "version"}
                or not isinstance(python.get("path"), str) or not python["path"].startswith("/")
                or not isinstance(python.get("sha256"), str) or len(python["sha256"]) != 64
                or any(c not in "0123456789abcdef" for c in python["sha256"]) or python.get("version") != "3.11"):
            problems.append("sandbox_python must be {path (absolute), sha256 (64 hex), version 3.11}")
    tasks = work.get("tasks") or {}
    if not isinstance(tasks, Mapping):
        return problems + ["tasks must map instance ids to objects"]
    for task, entry in tasks.items():
        if not isinstance(task, str) or not task or not isinstance(entry, Mapping):
            problems.append(f"tasks: {task!r} must name an object")
            continue
        extra = sorted(set(entry) - set(WORK_TASK_KEYS))
        if extra:
            problems.append(f"tasks.{task}: unknown keys {extra}")
        for key in ("pre_agent", "pre_verify"):
            steps = entry.get(key) or []
            if not isinstance(steps, list) or not all(isinstance(s, str) and s.strip() and "\0" not in s
                                                      for s in steps):
                problems.append(f"tasks.{task}.{key} must be a list of shell commands")
        if entry.get("agent_runtime", "reference") not in WORK_RUNTIMES:
            problems.append(f"tasks.{task}.agent_runtime must be one of {list(WORK_RUNTIMES)}")
        if not isinstance(entry.get("tolerate_image_files", False), bool):
            problems.append(f"tasks.{task}.tolerate_image_files must be a boolean")
    return problems


def parse_listing(text: str) -> list[dict]:
    """The entries of an ``IMAGE_LISTING`` output as ``layers.json`` file
    entries (Work copy only). A line the layer check could not compare
    (a path with a backslash, an ambiguous link line) raises ValueError."""
    entries = []
    for line in text.splitlines():
        if not line:
            continue
        parts = line.split(" ", 3)
        if len(parts) != 4 or len(parts[0]) != 1 or not parts[1].isdigit():
            raise ValueError(f"unexpected listing line {line[:200]!r}")
        kind, mode, size, rest = parts
        link = None
        if kind == "l":
            if rest.count(" -> ") != 1:
                raise ValueError(f"ambiguous link line {line[:200]!r}")
            rest, _, link = rest.partition(" -> ")
        if not rest.startswith("/") or "\\" in rest:
            raise ValueError(f"a path the layer check cannot compare: {rest[:200]!r}")
        entry: dict[str, Any] = {"type": kind, "mode": int(mode, 8), "path": rest}
        if kind == "f":
            entry["size"] = int(size)
        elif size != "-":
            raise ValueError(f"unexpected listing line {line[:200]!r}")
        if link is not None:
            entry["link"] = link
        entries.append(entry)
    return entries


def _under(path: str, root: str) -> bool:
    root = root.rstrip("/") or "/"
    return path == root or path.startswith(root.rstrip("/") + "/")


def work_layer_roots(doc: Mapping[str, Any], layer_ids: list[str], *, isolated: bool = False) -> list[str]:
    """The manifest roots of the planned layers, as the variant checks them."""
    roots: list[str] = []
    for layer in doc.get("layers") or []:
        if layer.get("id") not in layer_ids:
            continue
        for root in layer.get("roots") or []:
            if isolated and layer["id"] == "l_agent" and root in RELINKED_PYTHONS:
                continue
            if root not in roots:
                roots.append(root)
    return roots


@dataclass
class WorkLayers:
    """A Work variant of the layers document (``doc`` None: unchanged) and
    what the backend does after the setup."""

    doc: dict | None
    relink: list | None = None
    venv_python: str | None = None
    tolerated: dict = field(default_factory=dict)


def work_layers_doc(doc: Mapping[str, Any], layer_ids: list[str], *, isolated: bool = False, relink: bool = True,
                    image_entries: list[dict] = ()) -> WorkLayers:
    """The layers document a Work sandbox applies (Work copy only): with
    ``isolated`` the agent layer's shim installs without the version test and
    without the two relinks, which leave its manifest; without ``relink``
    (no image python3.11) the agent layer's bytecode relink leaves the setup
    (the backend runs it after); ``image_entries`` (the image's own files
    under the roots) join the manifest of each planned layer whose roots
    hold them and that does not list them itself, and a directory both list
    keeps the image's mode; every other entry of the layer stays as
    recorded. The recorded document is never changed; ValueError when it
    is not the recorded shape."""
    out = WorkLayers(doc=None)
    layers = list(doc.get("layers") or [])
    changed = False
    for index, layer in enumerate(layers):
        lid = layer.get("id")
        if lid not in layer_ids:
            continue
        new = dict(layer, recipe=dict(layer.get("recipe") or {}), files=list(layer.get("files") or []),
                   roots=list(layer.get("roots") or []))
        edited = False
        if lid == "l_agent" and isolated:
            shim = new["recipe"].get("shim_command") or ""
            if shim.count(SHIM_TEST) != 1 or shim.count(SHIM_USR_LOCAL) != 1:
                raise ValueError("the agent layer's shim command is not the recorded one")
            new["recipe"]["shim_command"] = shim.replace(SHIM_TEST, SHIM_TEST_ISOLATED).replace(SHIM_USR_LOCAL, "")
            by_path = {e.get("path"): e for e in new["files"]}
            relinked = [by_path.get(p) or {} for p in RELINKED_PYTHONS]
            venv = by_path.get(AGENT_VENV_PYTHON) or {}
            targets = {e.get("link") for e in relinked}
            if (any(e.get("type") != "l" for e in relinked) or len(targets) != 1 or venv.get("type") != "l"
                    or venv.get("link") != RELINKED_PYTHONS[0]):
                raise ValueError("the agent layer's manifest does not hold the recorded python links")
            out.venv_python = targets.pop()
            new["roots"] = [r for r in new["roots"] if r not in RELINKED_PYTHONS]
            new["files"] = [e for e in new["files"] if e.get("path") not in RELINKED_PYTHONS]
            edited = True
        if lid == "l_agent" and not relink and new["recipe"].get("pyc_relink"):
            out.relink = new["recipe"].pop("pyc_relink")
            edited = True
        if image_entries:
            files = new["files"]
            position = {e.get("path"): i for i, e in enumerate(files)}
            count = 0
            for entry in image_entries:
                if not any(_under(entry["path"], r) for r in new["roots"]):
                    continue
                i = position.get(entry["path"])
                if i is None:
                    files.append(dict(entry))
                    count += 1
                elif (entry["type"] == "d" and files[i].get("type") == "d"
                      and files[i].get("mode") != entry["mode"]):
                    # a directory the image already has keeps its mode (``mkdir -p`` leaves it)
                    files[i] = {**files[i], "mode": entry["mode"]}
                    count += 1
            if count:
                out.tolerated[lid] = count
                edited = True
        if edited:
            layers[index] = new
            changed = True
    if changed:
        out.doc = {**doc, "layers": layers}
    return out


def load_public_verify(path: str | os.PathLike) -> tuple[str, ...]:
    """``network-grade.json`` (WP9, rewritten only by ``prepare.py
    gate-freeze``): ``{"format": 1, "status": ..., "public_verify": [...]}``."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    ids = data.get("public_verify") if isinstance(data, dict) else None
    if (not isinstance(data, dict) or data.get("format") != 1 or not isinstance(ids, list)
            or not all(isinstance(i, str) and i for i in ids)):
        raise ValueError(f"{path}: expected {{format: 1, public_verify: [...]}}")
    return tuple(ids)


def load_allowed_ids(path: str | os.PathLike) -> frozenset[str]:
    """``network-grade-allowed.json`` (WP9): ``{"format": 1, "ids": [...]}``."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("format") != 1 or not isinstance(data.get("ids"), list):
        raise ValueError(f"{path}: expected {{format: 1, ids: [...]}}")
    return frozenset(str(i) for i in data["ids"])


# Optional collaborators (WP3, WP4, WP5).


def _ready_probe(port: int, path: str) -> str:
    """A ``python3.11 -I -S -c`` program that waits up to about 30 s for a
    loopback server to answer ``GET path``."""
    return ("import time, urllib.request as u\n"
            "for i in range(150):\n"
            "    try:\n"
            f"        u.urlopen('http://127.0.0.1:{int(port)}{path}', timeout=2).read(); raise SystemExit(0)\n"
            "    except SystemExit: raise\n"
            "    except Exception: time.sleep(0.2)\n"
            "raise SystemExit(1)\n")


def _call_with_optional(fn, *args, **optional):
    """Call ``fn(*args)`` adding only the keyword arguments it accepts."""
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        params = {}
    accepts_any = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())
    extra = {k: v for k, v in optional.items() if v is not None and (accepts_any or k in params)}
    return fn(*args, **extra)


def _accepts(fn, name: str) -> bool:
    """Whether ``fn`` takes the keyword argument ``name`` (Work copy only)."""
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return name in params or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())


def _sibling(name: str):
    package = __package__ or "d153nel"
    return importlib.import_module(f"{package}.{name}")


class ModuleLayers:
    """Interface I3 (WP4): ``plan(task_dir, phase)`` and
    ``async apply(broker, env_id, plan) -> ApplyResult(login_env, seconds)``."""

    def __init__(self, module: Any, layers_dir: str | None = None) -> None:
        self.module = module
        self.layers_dir = layers_dir

    def plan(self, task_dir: str, phase: str):
        return _call_with_optional(self.module.plan, task_dir, phase, layers_dir=self.layers_dir)

    async def apply(self, broker: AsyncBroker, env_id: str, plan, **context):
        return await _call_with_optional(self.module.apply, broker, env_id, plan,
                                         layers_dir=self.layers_dir, **context)


class NoLayers:
    """Explicit opt out for tests and rig checks only (never selected by a
    config file): no layer is applied and the backend captures the login
    environment itself."""

    def plan(self, task_dir: str, phase: str):
        return []

    async def apply(self, broker, env_id, plan, **context):
        return None


class ModuleMirror:
    """Interface I4 (WP5): ``archive_for(instance_id) -> Path``,
    ``verify_env(port, instance_id=..., network=...) -> dict`` and the in
    env server ``pymirrord.py``; with ``web_replay_dir`` (Work's dev
    verify) the module also names the extra servers (``services_for``)."""

    def __init__(self, module: Any, mirror_dir: str | None = None, web_replay_dir: str | None = None) -> None:
        self.module = module
        self.mirror_dir = mirror_dir
        self.web_replay_dir = web_replay_dir

    def archive_for(self, instance_id: str) -> Path:
        if self.web_replay_dir:  # passed by name, never dropped: a module that cannot take it fails here
            return Path(self.module.archive_for(instance_id, mirror_dir=self.mirror_dir,
                                                web_replay_dir=self.web_replay_dir))
        return Path(_call_with_optional(self.module.archive_for, instance_id, mirror_dir=self.mirror_dir))

    def verify_env(self, port: int, instance_id: str | None = None, network: str = "none") -> dict[str, str]:
        """The verify process's variables for a verify sandbox of
        ``network``. A ``public`` verify sandbox gets no GitHub raw proxy or
        CA variables (it reaches the hosts its tests need itself); an
        offline one keeps the loopback replay. ``network`` is always passed
        by name, never dropped: a module that cannot take it fails here
        instead of handing a public verify the loopback proxy."""
        if network not in NETWORKS:
            raise ValueError(f"verify network {network!r} is not one of {NETWORKS}")
        if self.web_replay_dir:
            return dict(self.module.verify_env(port, instance_id=instance_id, root=MIRROR_ROOT, network=network,
                                               mirror_dir=self.mirror_dir, web_replay_dir=self.web_replay_dir))
        return dict(self.module.verify_env(port, instance_id=instance_id, root=MIRROR_ROOT, network=network))

    def services(self, port: int, instance_id: str | None = None, network: str = "none") -> list[dict]:
        """The servers to start beside ``pymirrord`` (none without a web
        replay, so the Judge's verify sandboxes are unchanged)."""
        if not self.web_replay_dir:
            return []
        return list(self.module.services_for(port, instance_id, root=MIRROR_ROOT, network=network,
                                             mirror_dir=self.mirror_dir, web_replay_dir=self.web_replay_dir))

    def daemon(self) -> Path:
        return Path(self.module.__file__).with_name("pymirrord.py")


class NoMirror:
    """Explicit opt out for tests and rig checks only."""

    def archive_for(self, instance_id: str):
        return None

    def verify_env(self, port: int, instance_id: str | None = None, network: str = "none") -> dict[str, str]:
        return {}

    def daemon(self):
        return None


class ModuleRelay:
    """Interface I2 (WP3, ``relay/channel.py``): ``RelayChannel(broker,
    env_id, exec_id, proxy_url, sid)`` with ``async run()`` (serves until
    ``close()``, restarting relayd on the same port when its exec ends),
    ``async restart()``, ``stats()``; in env ``relayd.py run --port P --sid
    S`` (stdlib only, ``python3.11 -I -S``). When the channel class offers
    ``launch`` (install relayd, start it, return the channel) that is used;
    otherwise the backend installs and starts relayd itself."""

    def __init__(self, channel_module: Any) -> None:
        self.channel_module = channel_module
        self.channel_cls = channel_module.RelayChannel

    def files(self) -> dict[str, bytes]:
        relay_files = getattr(self.channel_module, "relay_files", None)
        if callable(relay_files):
            return dict(relay_files())
        directory = Path(self.channel_module.__file__).parent
        return {name: (directory / name).read_bytes() for name in ("relayd.py", "frames.py")
                if (directory / name).is_file()}

    def argv(self, port: int, sid: str, python: str | None = None) -> list[str]:
        return [python or PY311, "-I", "-S", f"{D153_DIR}/relayd.py", "run", "--port", str(port), "--sid", sid,
                "--run-dir", RUN_DIR]

    async def open(self, broker: AsyncBroker, env_id: str, proxy_url: str, sid: str, port: int, *, on_fault=None,
                   python: str | None = None):
        """``python``: the sandbox's interpreter when it is not the image's
        python3.11 (Work copy only); a channel that cannot take it refuses."""
        launch = getattr(self.channel_cls, "launch", None)
        if python is not None and not _accepts(launch if launch is not None else self.channel_cls, "python"):
            raise SandboxInfraError("the relay channel cannot run relayd on the sandbox's own python")
        if launch is not None:
            return await _call_with_optional(launch, broker, env_id, proxy_url, sid, on_fault=on_fault, python=python)
        for name, data in self.files().items():
            await broker.put_file(env_id, f"{D153_DIR}/{name}", data)
        exec_id = await broker.start_exec(env_id, self.argv(port, sid, python), service=SERVICE, cwd="/", user="root")
        return _call_with_optional(self.channel_cls, broker, env_id, exec_id, proxy_url, sid, on_fault=on_fault,
                                   python=python)


# Records.


class Records:
    """Append only JSON lines under ``records_dir`` (Judge private)."""

    def __init__(self, directory: str | os.PathLike) -> None:
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def append(self, name: str, record: dict) -> None:
        line = json.dumps(record, sort_keys=True, default=str) + "\n"
        with self._lock:
            with open(self.directory / name, "a", encoding="utf-8") as stream:
                stream.write(line)

    def write(self, name: str, value: dict) -> None:
        path = self.directory / name
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(value, indent=1, sort_keys=True, default=str) + "\n")
        os.replace(tmp, path)


# The sandbox.


class RsiSandbox:
    """One NEL sandbox = one broker env with one service."""

    def __init__(self, spec: SandboxSpec, manager: "RsiSandboxManager") -> None:
        self._spec = spec
        self._mgr = manager
        self.phase = "agent" if "HARBOR_TASK_DIR" in (spec.env or {}) else "verify"
        self.pin: Pin | None = None
        self.task: str | None = None
        self.network: str | None = None
        self.env_id: str | None = None
        self.last_env_id: str | None = None
        self.handle: str | None = None
        self._holds_handle = False
        self._started = False
        self._stopped = False
        self._endpoints: dict[str, str] = {}
        self._login_env: dict[str, str] = {}
        self._extra_env: dict[str, str] = {}
        self._shell = "/bin/sh"
        self._cwd = "/"
        self._python = PY311  # Work copy: the bundled CPython 3.11 when the image has none
        self._relay: Any = None
        self._relay_task: asyncio.Task | None = None
        self._background: dict[str, str] = {}
        self.relay_restarts = 0
        self.counters = {"execs": 0, "staged": 0, "e2big": 0, "timeouts": 0, "truncated": 0}
        self.started_at: float | None = None
        self.setup_seconds: float | None = None
        self.cpus: int | None = None
        self.cpus_source: str | None = None

    # Protocol properties.
    @property
    def spec(self) -> SandboxSpec:
        return self._spec

    @property
    def is_running(self) -> bool:
        return self._started and not self._stopped

    @property
    def container_ip(self) -> str | None:
        return None

    @property
    def login_env(self) -> dict[str, str]:
        return dict(self._login_env)

    def resolve_outside_endpoint(self, url: str) -> str:
        parsed = urlparse(url)
        for registered in self._endpoints.values():
            if urlparse(registered).netloc == parsed.netloc:
                return resolve_endpoint(url)
        raise RuntimeError("resolve_outside_endpoint() requires a registered OutsideEndpoint")

    def resolved_endpoint_url(self, env_var: str) -> str | None:
        url = self._endpoints.get(env_var)
        return None if url is None else resolve_endpoint(url)

    async def __aenter__(self) -> "RsiSandbox":
        await self.start()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.stop()

    # Start.

    def _task_dir(self) -> str | None:
        task_dir = (self._spec.env or {}).get("HARBOR_TASK_DIR")
        if task_dir:
            return task_dir
        if self._spec.environment_dir:
            return str(PurePosixPath(self._spec.environment_dir).parent)
        return None

    def _container_env(self) -> dict[str, str]:
        """What the reference put in the container's environment: the spec
        env (with NEL's global env already merged by ``resolve_spec``) and
        the resolved outside endpoints (``ecs_fargate.py:1745-1757``)."""
        env = dict(self._spec.env or {})
        for env_var, url in self._endpoints.items():
            env[env_var] = resolve_endpoint(url)
        return env

    async def start(self, *, outside_endpoints: list[OutsideEndpoint] | None = None) -> None:
        if self._started or self._stopped:
            return
        mgr = self._mgr
        for endpoint in outside_endpoints or ():
            self._endpoints[endpoint.env_var] = endpoint.url
        started = time.monotonic()
        try:
            self.pin = mgr.pin_for(self._spec)
            self.task = self.pin.task
            self.network = mgr.network_for(self.phase, self.task)
            self._cwd = (self._spec.workdir or self.pin.workdir) if self.pin.kind == "swe" else self.pin.workdir
            self.handle = await mgr._acquire_handle(self.pin.ref)
            self._holds_handle = True
            await self._create_env()
            self._started = True
            self.started_at = time.time()
            if mgr.cfg.benchmark == "swe":
                await self._check_python311()
            login = await self._apply_layers()
            if login is None:
                login, shell, facts = await self._capture_login_env()
            else:
                shell, facts = await self._which_bash(login)
            self.cpus, self.cpus_source = cpu_count(facts, mgr.cfg.cpus)
            self._login_env = {**cpu_environment(self.cpus), **login, **EXEC_SERVER_ENV}
            self._shell = shell or "/bin/sh"
            if mgr.cfg.benchmark == "swe":
                await self._run_task_steps()
            if mgr.cfg.benchmark == "swe" and self.phase == "verify":
                await self._start_mirror()
            if mgr.cfg.benchmark == "swe" and self.phase == "agent" and mgr.cfg.relay:
                await self._start_relay()
            self.setup_seconds = round(time.monotonic() - started, 3)
            mgr._event("start", self, seconds=self.setup_seconds, login_path=self._login_env.get("PATH"),
                       shell=self._shell, cpus=self.cpus, cpus_source=self.cpus_source, nproc=facts.get("nproc"),
                       cgroup=cgroup_cpus(facts))
        except BaseException as error:
            await self.stop()
            if isinstance(error, (InfraError, asyncio.CancelledError, KeyboardInterrupt, SystemExit)):
                if isinstance(error, InfraError):
                    mgr._fault(self, "start", str(error))
                raise
            mgr._fault(self, "start", f"{type(error).__name__}: {error}")
            raise SandboxInfraError(f"sandbox start failed for {self.task or self._spec.image}: "
                                    f"{type(error).__name__}: {error}") from error

    async def _create_env(self) -> None:
        mgr, cfg = self._mgr, self._mgr.cfg
        spec = {
            "version": 1,
            "network": self.network,
            "lifetime_sec": cfg.lifetime_sec,
            "disk_mb": cfg.disk_mb,
            "services": {SERVICE: {
                "image": self.handle,
                "command": list(KEEPALIVE),
                "working_dir": self._cwd,
                "user": "root",
                "cpus": cfg.cpus,
                "memory_mb": cfg.memory_mb,
            }},
        }
        last: Any = None
        for attempt in range(1, cfg.start_attempts + 1):
            created = await mgr.broker.call("env_create", spec, wait_quota=True, quota_max_sec=cfg.quota_wait_sec)
            self.env_id = self.last_env_id = created["env_id"]
            mgr.live[self.env_id] = self
            await mgr.broker.call("env_start", self.env_id, 600, wait_quota=True, quota_max_sec=cfg.quota_wait_sec)
            status = await mgr.broker.call("wait_env", self.env_id, 900)
            if status.get("state") == "ready":
                return
            last = status
            mgr._fault(self, "env_not_ready", json.dumps(status, default=str)[:1000], attempt=attempt)
            await self._destroy_env()
        raise SandboxInfraError(f"env for {self.task} not ready after {cfg.start_attempts} attempts: {last}")

    async def _raw(self, argv: list[str], *, timeout: float = 120, env: dict | None = None):
        return await self._mgr.broker.run(self.env_id, argv, service=SERVICE, cwd=self._cwd, user="root",
                                          env=env or {}, timeout_sec=timeout)

    async def _check_python311(self) -> None:
        """V3-OC-10 per sandbox: relayd and pymirrord need it."""
        try:
            outcome = await self._raw([PY311, "-I", "-S", "-c", PY311_CHECK], timeout=60)
        except BrokerError as error:
            raise SandboxInfraError(f"{self.task}: python3.11 check failed: {error}") from error
        version = outcome.stdout.decode(errors="replace").strip()
        if outcome.state != "exited" or outcome.exit_code != 0 or version != "3.11":
            if self._mgr.work_python is not None:  # Work copy: bring the pinned one
                await self._install_work_python()
                return
            raise SandboxInfraError(f"{self.task}: {PY311} is not runnable (state {outcome.state}, "
                                    f"rc {outcome.exit_code}, version {version!r}; V3-OC-10)")

    async def _install_work_python(self) -> None:
        """Work copy only: the pinned standalone CPython 3.11 unpacked at
        ``WORK_PYTHON_DIR`` (nothing of the image changes), then checked."""
        mgr = self._mgr
        started = time.monotonic()
        archive = await asyncio.to_thread(mgr.work_python_archive)
        remote = f"{D153_DIR}/stage/python311.tar.gz"
        await mgr.broker.put_path(self.env_id, archive, remote, file_mode=0o644)
        done = await self._raw(["/bin/sh", "-c", f"mkdir -p {WORK_PYTHON_DIR} && tar -xzf {remote} -C {WORK_PYTHON_DIR} "
                                f"--strip-components=1 --no-same-owner && rm -f {remote}"], timeout=600)
        if done.state != "exited" or done.exit_code != 0:
            raise SandboxInfraError(f"{self.task}: unpacking the bundled CPython 3.11 failed (rc {done.exit_code}): "
                                    f"{done.stderr[-500:]!r}")
        check = await self._raw([WORK_PYTHON, "-I", "-S", "-c", PY311_CHECK], timeout=60)
        version = check.stdout.decode(errors="replace").strip()
        if check.state != "exited" or check.exit_code != 0 or version != "3.11":
            raise SandboxInfraError(f"{self.task}: the bundled CPython 3.11 does not run in this image (rc "
                                    f"{check.exit_code}, version {version!r}; it needs glibc 2.17 or later): "
                                    f"{check.stderr[-500:]!r}")
        self._python = WORK_PYTHON
        mgr._count("work_python_installed")
        mgr._event("work_python", self, python=WORK_PYTHON, seconds=round(time.monotonic() - started, 3))

    async def _run_task_steps(self) -> None:
        """Work copy only: the task's ``pre_agent`` or ``pre_verify`` commands
        (``work.tasks``), each ``<bash> -c`` in the login environment and the
        work directory, before NeMo Evaluator sees the sandbox."""
        entry = self._mgr.work_task(self.task)
        key = "pre_agent" if self.phase == "agent" else "pre_verify"
        steps = list((entry or {}).get(key) or ())
        if not steps:
            return
        started = time.monotonic()
        prefix = [ENV_BIN, "-i", *[f"{k}={v}" for k, v in self._login_env.items()]]
        for index, command in enumerate(steps, 1):
            outcome = await self._raw(prefix + [self._shell, "-c", command], timeout=WORK_STEP_TIMEOUT)
            if outcome.state != "exited" or outcome.exit_code != 0:
                raise SandboxInfraError(f"{self.task}: {key} step {index} of {len(steps)} failed (state "
                                        f"{outcome.state}, rc {outcome.exit_code}): "
                                        f"{outcome.stderr.decode(errors='replace')[-1500:]}")
        self._mgr._event("task_steps", self, key=key, steps=len(steps), seconds=round(time.monotonic() - started, 3))

    async def _work_layers(self, plan) -> WorkLayers | None:
        """Work copy only: the layers document this sandbox applies when it is
        not the recorded one (``work_layers_doc``); None when it is."""
        mgr = self._mgr
        entry = mgr.work_task(self.task) or {}
        relink = self._python == PY311
        ids = [getattr(ref, "id", str(ref)) for ref in plan]
        isolated = entry.get("agent_runtime") == "isolated" and "l_agent" in ids
        tolerate = bool(entry.get("tolerate_image_files"))
        if not (isolated or tolerate or (not relink and "l_agent" in ids)):
            return None
        layers = mgr.layers
        if not isinstance(layers, ModuleLayers) or not _accepts(layers.module.apply, "layers"):
            raise SandboxInfraError(f"{self.task}: Work's layer variants need the layers module")
        base = layers.module.load_layers(layers_dir=layers.layers_dir)
        entries: list[dict] = []
        if tolerate:
            roots = work_layer_roots(base, ids, isolated=isolated)
            listing = await self._raw(["/bin/sh", "-c", IMAGE_LISTING, "sh", *roots], timeout=300)
            if listing.state != "exited" or listing.exit_code != 0 or listing.truncated:
                raise SandboxInfraError(f"{self.task}: listing the image's files under the layer roots failed (rc "
                                        f"{listing.exit_code}): {listing.stderr[-500:]!r}")
            try:
                entries = parse_listing(listing.stdout.decode("utf-8"))
            except ValueError as error:  # UnicodeDecodeError included
                raise SandboxInfraError(f"{self.task}: {error}") from error
        try:
            variant = work_layers_doc(base, ids, isolated=isolated, relink=relink, image_entries=entries)
        except ValueError as error:
            raise SandboxInfraError(f"{self.task}: {error}") from error
        return variant if variant.doc is not None else None

    async def _after_work_layers(self, variant: WorkLayers) -> None:
        """Work copy only: what the variant moved out of the setup."""
        mgr = self._mgr
        if variant.relink:
            script, listing = f"{RUN_DIR}/pyc_relink.py", f"{RUN_DIR}/pyc_relink.lst"
            await mgr.broker.put_file(self.env_id, script, mgr.layers.module.PYC_RELINK.encode())
            await mgr.broker.put_file(self.env_id, listing, "".join(
                f"{a}\t{b}\t{c}\n" for a, b, c in variant.relink).encode())
            done = await self._raw([self._python, "-I", "-S", "-B", script, listing], timeout=300)
            if done.state != "exited" or done.exit_code != 0:
                raise SandboxInfraError(f"{self.task}: the agent layer's bytecode relink failed: "
                                        f"{done.stderr[-500:]!r}")
            await self._raw(["/bin/rm", "-f", script, listing], timeout=60)
        if variant.venv_python:
            done = await self._raw(["/bin/ln", "-sfn", variant.venv_python, AGENT_VENV_PYTHON], timeout=60)
            check = await self._raw([AGENT_VENV_PYTHON, "-I", "-S", "-c", PY311_CHECK], timeout=60)
            if done.exit_code != 0 or check.state != "exited" or check.exit_code != 0:
                raise SandboxInfraError(f"{self.task}: the agent venv does not run on {variant.venv_python}: "
                                        f"{(done.stderr + check.stderr)[-500:]!r}")
        mgr._event("work_layers", self, relink=bool(variant.relink), venv_python=variant.venv_python,
                   tolerated=variant.tolerated)

    async def _apply_layers(self) -> dict[str, str] | None:
        layers = self._mgr.layers
        if layers is None:
            return None
        task_dir = self._task_dir()
        plan = layers.plan(task_dir, self.phase)
        if not plan:
            return None
        variant = await self._work_layers(plan)
        extra = {"layers": variant.doc} if variant is not None else {}
        result = await layers.apply(self._mgr.broker, self.env_id, plan, service=SERVICE,
                                    image_env=self.pin.env_dict(), container_env=self._container_env(),
                                    cwd=self._cwd, **extra)
        if variant is not None:
            await self._after_work_layers(variant)
        login = getattr(result, "login_env", None)
        if login is None and isinstance(result, Mapping):
            login = result.get("login_env")
        if login is None:
            return None
        merged = dict(login)
        # The reference container had these before its login shell ran.
        for key, value in self._container_env().items():
            merged.setdefault(key, value)
        merged = self._drop_platform_vars(merged)
        self._mgr._event("layers", self, plan=[str(item) for item in plan],
                         seconds=getattr(result, "seconds", None))
        return merged

    def _drop_platform_vars(self, login: dict[str, str]) -> dict[str, str]:
        keep = {**self.pin.env_dict(), **self._container_env()}
        dropped = []
        for key, value in E2B_PROFILE_VARS.items():
            if login.get(key) == value and key not in keep:
                del login[key]
                dropped.append(key)
        login.pop("_", None)
        if dropped:
            self._mgr._count("e2b_profile_vars_dropped", len(dropped))
        return login

    def _start_environment(self) -> list[str]:
        """``env -i`` assignments of the container start: image config Env,
        ``HOME`` as Docker sets it for root, then the container env."""
        env = self.pin.env_dict()
        env.setdefault("HOME", "/root")
        env.update(self._container_env())
        return [f"{k}={v}" for k, v in env.items()]

    async def _capture_login_env(self) -> tuple[dict[str, str], str | None, dict[str, str]]:
        argv = [ENV_BIN, "-i", *self._start_environment(), "/bin/sh", "-lc", CAPTURE_SCRIPT]
        outcome = await self._raw(argv, timeout=120)
        if outcome.state != "exited" or outcome.exit_code != 0 or _START not in outcome.stdout:
            raise SandboxInfraError(f"{self.task}: login environment capture failed (state {outcome.state}, "
                                    f"rc {outcome.exit_code}): {outcome.stderr[-500:]!r}")
        head, _, env_part = outcome.stdout.rpartition(_START)
        shell = head.rpartition(_BASH)[2].decode(errors="replace").strip() if _BASH in head else ""
        return self._drop_platform_vars(parse_environ(env_part)), shell or None, parse_cpu_facts(head)

    async def _which_bash(self, login: dict[str, str]) -> tuple[str | None, dict[str, str]]:
        argv = [ENV_BIN, "-i", f"PATH={login.get('PATH', '')}", "/bin/sh", "-c", WHICH_BASH_CPUS]
        outcome = await self._raw(argv, timeout=60)
        shell = outcome.stdout.partition(_CPU)[0].decode(errors="replace").strip()
        return shell or None, parse_cpu_facts(outcome.stdout)

    async def _start_mirror(self) -> None:
        mgr, cfg = self._mgr, self._mgr.cfg
        if cfg.mode == "gate-swe-online":
            self._extra_env = {k: v.replace("{instance_id}", self.task or "") for k, v in cfg.online_verify_env.items()}
            return
        mirror = mgr.mirror
        # Building an instance archive reads and hashes hundreds of MB: off
        # the event loop, so the shard's other sandboxes and relays go on.
        archive = await asyncio.to_thread(mirror.archive_for, self.task) if mirror is not None else None
        if archive is None:
            return
        broker = mgr.broker
        archive = Path(archive)
        if archive.is_dir():
            await broker.put_path(self.env_id, archive, MIRROR_ROOT, file_mode=None)
        elif _plain_tar(archive):
            with open(archive, "rb") as stream:
                await broker.put_tar(self.env_id, MIRROR_ROOT, stream)
        else:
            remote = f"{D153_DIR}/stage/{archive.name}"
            await broker.put_path(self.env_id, archive, remote)
            done = await self._raw(["/bin/sh", "-c", f"mkdir -p {MIRROR_ROOT} && tar -xf {shlex.quote(remote)} "
                                    f"-C {MIRROR_ROOT} && rm -f {shlex.quote(remote)}"], timeout=600)
            if done.exit_code != 0:
                raise SandboxInfraError(f"{self.task}: mirror archive unpack failed: {done.stderr[-500:]!r}")
        daemon = mirror.daemon()
        await broker.put_file(self.env_id, f"{D153_DIR}/pymirrord.py", Path(daemon).read_bytes())
        port = cfg.mirror_port
        self._background["pymirrord"] = await broker.start_exec(
            self.env_id, [self._python, "-I", "-S", f"{D153_DIR}/pymirrord.py", "--root", MIRROR_ROOT, "--port", str(port)],
            service=SERVICE, cwd="/", user="root")
        ready = await self._raw([self._python, "-I", "-S", "-c", _ready_probe(port, "/simple/")], timeout=90)
        if ready.exit_code != 0:
            raise SandboxInfraError(f"{self.task}: pymirrord did not answer on 127.0.0.1:{port}")
        # The instance and the sandbox's network are named. The GitHub raw
        # settings must not depend on a context variable set in the archive
        # builder's thread (``to_thread`` runs it in a copied context), and
        # a public verify sandbox must not get the loopback proxy, which
        # refuses every host but the recorded ones (its network tests would
        # fail and gold would score 0). Passed by name, never dropped.
        self._extra_env = dict(mirror.verify_env(port, instance_id=self.task, network=self.network))
        services = mirror.services(port, self.task, self.network) if hasattr(mirror, "services") else []
        for item in services:
            # Work's dev verify only (web_replay_dir): the recorded web replay server.
            name = str(item["name"])
            argv = [str(a) for a in item["argv"]]
            if argv and argv[0] == PY311:  # Work copy: the sandbox's own interpreter
                argv[0] = self._python
            self._background[name] = await broker.start_exec(self.env_id, argv, service=SERVICE, cwd="/", user="root")
            ready = await self._raw([self._python, "-I", "-S", "-c", _ready_probe(int(item["port"]), item["ready_path"])],
                                    timeout=90)
            if ready.exit_code != 0:
                raise SandboxInfraError(f"{self.task}: {name} did not answer on 127.0.0.1:{item['port']}")
        extra = {"services": [str(item["name"]) for item in services]} if services else {}
        mgr._event("mirror", self, port=port, env_keys=sorted(self._extra_env), **extra)

    async def _start_relay(self) -> None:
        """relayd on the proxy's own port, so the in sandbox URL has the
        reference tunnel's form ``http://127.0.0.1:<P>/s/<sid>``; the Judge
        side channel posts to ``<proxy>/s/<sid>``."""
        mgr = self._mgr
        url = self._endpoints.get("MODEL_BASE_URL")
        if not url:
            raise SandboxInfraError(f"{self.task}: relay requested without a MODEL_BASE_URL endpoint")
        parsed = urlparse(url)
        parts = [p for p in parsed.path.split("/") if p]
        if len(parts) < 2 or parts[-2] != "s" or parsed.scheme != "http" or not parsed.port:
            raise SandboxInfraError(f"{self.task}: endpoint {url!r} is not http://<proxy>:<port>/s/<sid>")
        sid = parts[-1]
        proxy_url = f"http://{parsed.netloc}" + "/".join([""] + parts[:-2])

        def on_fault(record: dict) -> None:
            mgr._fault(self, "relay_" + str(record.get("kind", "fault")), json.dumps(record, default=str)[:1000])

        channel = await mgr.relay.open(mgr.broker, self.env_id, proxy_url, sid, parsed.port, on_fault=on_fault,
                                       **({"python": self._python} if self._python != PY311 else {}))
        self._relay = channel
        self._relay_task = asyncio.ensure_future(self._supervise_relay(channel))
        wait_ready = getattr(channel, "wait_ready", None)
        if callable(wait_ready):
            try:
                hello = await wait_ready(mgr.cfg.relay_ready_sec)
            except asyncio.TimeoutError as error:
                raise SandboxInfraError(f"{self.task}: relayd sent no HELLO within "
                                        f"{mgr.cfg.relay_ready_sec} s") from error
            mgr._event("relay", self, port=parsed.port, hello=hello)

    async def _supervise_relay(self, channel) -> None:
        """Run the channel for the sandbox's life. A channel whose ``run``
        returns while it is still open (its relayd ended) is restarted on
        the same port; one that closed itself (restart cap) is recorded."""
        while not self._stopped:
            try:
                await channel.run()
            except asyncio.CancelledError:
                raise
            except Exception as error:  # noqa: BLE001
                self._mgr._fault(self, "relay", f"{type(error).__name__}: {error}")
            if self._stopped:
                return
            if getattr(channel, "closed", False):
                self._mgr._fault(self, "relay_closed", "the relay channel closed while the sandbox lives")
                return
            self.relay_restarts += 1
            self._mgr._count("relay_restarts")
            try:
                await channel.restart()
            except asyncio.CancelledError:
                raise
            except Exception as error:  # noqa: BLE001
                self._mgr._fault(self, "relay_restart", f"{type(error).__name__}: {error}")
            await asyncio.sleep(1.0)

    async def _stop_relay(self) -> dict | None:
        channel, task = self._relay, self._relay_task
        self._relay, self._relay_task = None, None
        stats = None
        if channel is not None and callable(getattr(channel, "close", None)):
            try:
                stats = await asyncio.wait_for(channel.close(), timeout=30)
            except BaseException as error:  # noqa: BLE001 (the env is destroyed next anyway)
                if isinstance(error, (KeyboardInterrupt, SystemExit)):
                    raise
                self._mgr._fault(self, "relay_close", f"{type(error).__name__}: {error}")
        if task is not None:
            task.cancel()
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=10)
            except BaseException:  # noqa: BLE001 (cancelled or failed)
                pass
        if stats is None and channel is not None and callable(getattr(channel, "stats", None)):
            try:
                stats = channel.stats()
            except Exception:  # noqa: BLE001
                stats = None
        if isinstance(stats, Mapping):
            self.relay_restarts = max(self.relay_restarts, int(stats.get("restarts") or 0))
        return dict(stats) if isinstance(stats, Mapping) else None

    async def _mirror_census(self) -> None:
        """pymirrord (and a web replay server) log one JSON line per request
        on stderr: keep them (at most 4 MiB each) as the census of what this
        verifier asked for."""
        await self._census_of("pymirrord")
        for name in sorted(set(self._background) - {"pymirrord", "relayd"}):
            await self._census_of(name, service=name)

    async def _census_of(self, name: str, **tag) -> None:
        exec_id = self._background.get(name)
        if exec_id is None or self.env_id is None:
            return
        chunks, offsets = [], [0, 0]
        try:
            for _ in range(4):
                view = await self._mgr.broker.call("exec_wait", exec_id, offsets[0], offsets[1], 0, MIB)
                data = base64.b64decode(view.get("stderr_b64") or b"")
                chunks.append(data)
                offsets = [view.get("stdout_offset", offsets[0]), view.get("stderr_offset", offsets[1])]
                if not data or offsets[1] >= view.get("stderr_total", offsets[1]):
                    break
        except BrokerError:
            return
        for line in b"".join(chunks).decode("utf-8", "replace").splitlines()[:20000]:
            try:
                entry = json.loads(line)
            except ValueError:
                entry = {"text": line[:500]}
            self._mgr.records.append("mirror-census.jsonl", {"task": self.task, "env_id": self.env_id,
                                                             "entry": entry, **tag})

    # Stop.

    async def _destroy_env(self) -> None:
        if self.env_id is None:
            return
        env_id = self.env_id
        try:
            await self._mgr.broker.call("env_destroy", env_id)
        except BrokerError as error:
            if "not found" not in str(error).lower() and error.code not in ("invalid",):
                self._mgr._fault(self, "env_destroy", str(error))
                self._mgr.leaked_envs.add(env_id)
        finally:
            self._mgr.live.pop(env_id, None)
            self.env_id = None

    async def stop(self) -> None:
        if self._stopped:
            return
        self._stopped = True
        relay_stats = await self._stop_relay()
        await self._mirror_census()
        env_id = self.env_id
        try:
            await self._destroy_env()
        finally:
            if self._holds_handle:
                self._holds_handle = False
                await self._mgr._release_handle(self.pin.ref)
            if env_id is not None:
                self._mgr._event("stop", self, env=env_id, relay_restarts=self.relay_restarts, relay=relay_stats,
                                 lived=None if self.started_at is None else round(time.time() - self.started_at, 1),
                                 **self.counters)

    # Exec.

    async def exec(self, command: str, timeout_sec: float = 180, *, cwd: str | None = None,
                   env: dict[str, str] | None = None, user: str | int | None = None) -> ExecResult:
        if not self.is_running or self.env_id is None:
            raise RuntimeError("sandbox is not running")
        mgr = self._mgr
        shell_cmd = ecs_shell_command(command, cwd, env, user)
        seconds = int(timeout_sec)
        self.counters["execs"] += 1
        # What the reference exec server answers before its command runs, in
        # its order: an empty ``cmd`` is HTTP 400, which the exec client
        # raises (``ecs_fargate.py:712-714,896-897``); ``subprocess.run``
        # refuses an argument it cannot encode or one with a NUL, and the
        # kernel one of 128 KiB or more, each as ``rc -1`` with the
        # exception text (``ecs_fargate.py:716-724``).
        if not shell_cmd:
            raise RuntimeError('POST /exec failed (HTTP 400): {"error": "missing \'cmd\'"}')
        try:
            encoded = shell_cmd.encode("utf-8", "surrogateescape")
        except UnicodeEncodeError as error:
            return ExecResult(stdout="", stderr=str(error), return_code=-1)
        if b"\0" in encoded:
            return ExecResult(stdout="", stderr="embedded null byte", return_code=-1)
        if len(encoded) + 1 > ARG_STRLEN_MAX:
            # The reference exec server's subprocess.run got E2BIG from execve.
            self.counters["e2big"] += 1
            mgr._count("e2big")
            mgr._fault(self, "e2big", f"command of {len(encoded)} bytes", bytes=len(encoded))
            return ExecResult(stdout="", stderr=f"[Errno 7] Argument list too long: '{self._shell}'",
                              return_code=-1)
        if seconds <= 0:
            self.counters["timeouts"] += 1
            return ExecResult(stdout="", stderr=f"timed out after {seconds}s", return_code=124)
        prefix = [ENV_BIN, "-i", *[f"{k}={v}" for k, v in {**self._login_env, **self._extra_env}.items()]]
        argv = prefix + [self._shell, "-c", shell_cmd]
        if (argv_bytes(argv) > COMMAND_CAP or control_bytes(argv) > CONTROL_CAP - CONTROL_MARGIN
                or not _strict_utf8(shell_cmd)):
            # Staged: over the broker's 64 KiB argv cap, over the client's
            # JSON control limit (non ASCII text is escaped there), or bytes
            # the broker's UTF-8 argv cannot carry (surrogate escapes that
            # the reference passed to bash as raw bytes).
            self.counters["staged"] += 1
            mgr._count("staged_commands")
            path = f"{RUN_DIR}/cmd-{self.counters['staged']}-{uuid.uuid4().hex[:8]}.sh"
            try:
                await mgr.broker.put_file(self.env_id, path, encoded, mode=0o600)
            except BrokerError as error:
                raise SandboxConnectionError(f"staging a long command failed: {error}") from error
            argv = prefix + ["/bin/sh", "-c", STAGED_WRAPPER, "sh", path, self._shell]
            mgr._event("staged", self, bytes=len(encoded))
            if argv_bytes(argv) > COMMAND_CAP or control_bytes(argv) > CONTROL_CAP - CONTROL_MARGIN:
                raise SandboxConnectionError("the login environment alone exceeds the exec request limits")
        try:
            outcome = await mgr.broker.run(self.env_id, argv, service=SERVICE, cwd=self._cwd, user="root",
                                           env={}, timeout_sec=seconds)
        except BrokerError as error:
            mgr._fault(self, "exec", str(error))
            raise SandboxConnectionError(f"exec failed: {error}") from error
        if outcome.truncated:
            self.counters["truncated"] += 1
            mgr._count("truncated_outputs")
            mgr._fault(self, "output_truncated", "exec output passed max_exec_output_bytes",
                       stdout=len(outcome.stdout), stderr=len(outcome.stderr))
        state = outcome.state
        if state == "timed_out" or (state == "killed" and outcome.killed_by_client):
            self.counters["timeouts"] += 1
            mgr._count("exec_timeouts")
            return ExecResult(stdout="", stderr=f"timed out after {seconds}s", return_code=124)
        if state == "exited" or (state == "killed" and outcome.reason == "interrupt"):
            code = outcome.exit_code
            return ExecResult(stdout=outcome.stdout.decode("utf-8", errors="replace"),
                              stderr=outcome.stderr.decode("utf-8", errors="replace"),
                              return_code=-1 if code is None else code)
        mgr._fault(self, "exec_lost", f"state {state} reason {outcome.reason}")
        raise SandboxConnectionError(f"sandbox exec ended as {state} ({outcome.reason}); the sandbox is gone")

    # Files.

    async def upload(self, local_path: Path, remote_path: str) -> None:
        """As the reference exec server writes: regular files with the
        default mode 0644; a directory uploads its files (not empty
        directories), here in one stage."""
        if not self.is_running or self.env_id is None:
            raise RuntimeError("sandbox is not running")
        local = Path(local_path)
        try:
            if local.is_dir():
                with tempfile.TemporaryFile() as spool:
                    _tar_files_only(local, PurePosixPath(remote_path).name, spool)
                    await self._mgr.broker.put_tar(self.env_id, str(PurePosixPath(remote_path).parent), spool)
            else:
                await self._mgr.broker.put_path(self.env_id, local, remote_path, file_mode=0o644)
        except BrokerError as error:
            raise SandboxConnectionError(f"upload to {remote_path} failed: {error}") from error

    async def download(self, remote_path: str, local_path: Path) -> None:
        if not self.is_running or self.env_id is None:
            raise RuntimeError("sandbox is not running")
        path = remote_path
        for _ in range(2):
            with tempfile.TemporaryFile() as spool:
                try:
                    await self._mgr.broker.fetch_tar(self.env_id, path, spool,
                                                     max_bytes=self._mgr.cfg.download_max_bytes)
                except BrokerError as error:
                    if error.code == "invalid" and ("does not exist" in str(error) or error.field == "path"):
                        raise FileNotFoundError(remote_path) from error
                    raise SandboxConnectionError(f"download of {remote_path} failed: {error}") from error
                spool.seek(0)
                with tarfile.open(fileobj=spool, mode="r:") as archive:
                    members = [m for m in archive.getmembers() if m.name not in (".", "./")]
                    if len(members) != 1:
                        raise RuntimeError(f"download {remote_path}: not a single file")
                    member = members[0]
                    if member.issym():
                        resolved = await self._raw(["readlink", "-f", path], timeout=30)
                        path = resolved.stdout.decode(errors="replace").strip()
                        if resolved.exit_code != 0 or not path:
                            raise FileNotFoundError(remote_path)
                        continue
                    if not member.isfile():
                        raise RuntimeError(f"download {remote_path}: not a regular file")
                    dest = Path(local_path)
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    source = archive.extractfile(member)
                    with open(dest, "wb") as out:
                        while True:
                            chunk = source.read(MIB)
                            if not chunk:
                                break
                            out.write(chunk)
                    return
        raise FileNotFoundError(remote_path)


def parse_environ(data: bytes) -> dict[str, str]:
    """``/proc/<pid>/environ`` bytes to a mapping, without ``_`` (the shell
    sets it per command)."""
    env: dict[str, str] = {}
    for item in data.split(b"\0"):
        if not item:
            continue
        key, sep, value = item.decode("utf-8", errors="replace").partition("=")
        if sep and key and key != "_":
            env[key] = value
    return env


def parse_cpu_facts(data: bytes) -> dict[str, str]:
    """The ``CPU_FACTS`` lines of a probe's output: ``cpu.max``, ``cfs`` and ``nproc``."""
    facts: dict[str, str] = {}
    for part in data.split(_CPU)[1:]:
        key, sep, value = part.split(b"\n", 1)[0].decode("utf-8", errors="replace").partition("=")
        if sep and key in ("cpu.max", "cfs", "nproc"):
            facts[key] = value.strip()
    return facts


def cgroup_cpus(facts: Mapping[str, str]) -> float | None:
    """The cgroup CPU limit in CPUs (v2 ``cpu.max``, else v1 CFS), None when unlimited or unread."""
    for key in ("cpu.max", "cfs"):
        parts = (facts.get(key) or "").split()
        if len(parts) == 2 and parts[0] not in ("max", "-1"):
            try:
                quota, period = int(parts[0]), int(parts[1])
            except ValueError:
                continue
            if quota > 0 and period > 0:
                return quota / period
    return None


def cpu_count(facts: Mapping[str, str], shape_cpus: float) -> tuple[int, str]:
    """The CPUs a sandbox's tools should use (the smallest of the shape's,
    the cgroup limit and nproc), and which bound set it."""
    candidates = [(int(shape_cpus), "shape")]
    limit = cgroup_cpus(facts)
    if limit is not None:
        candidates.append((max(1, math.ceil(limit - 1e-9)), "cgroup"))
    try:
        nproc = int(facts.get("nproc") or 0)
    except ValueError:
        nproc = 0
    if nproc > 0:
        candidates.append((nproc, "nproc"))
    count, source = min(candidates, key=lambda item: item[0])
    return max(1, count), source


def cpu_environment(count: int) -> dict[str, str]:
    """The CPU variables of the login environment."""
    return {name: str(count) for name in CPU_VARS}


def _plain_tar(path: Path) -> bool:
    with open(path, "rb") as stream:
        head = stream.read(6)
    if head[:2] == b"\x1f\x8b" or head[:3] == b"BZh" or head[:6] == b"\xfd7zXZ\x00" or head[:4] == b"\x28\xb5\x2f\xfd":
        return False
    try:
        return tarfile.is_tarfile(path)
    except OSError:
        return False


def _tar_files_only(root: Path, arcname: str, target) -> None:
    with tarfile.open(fileobj=target, mode="w", format=tarfile.PAX_FORMAT) as archive:
        for child in sorted(root.rglob("*")):
            if child.is_file():
                data = child.read_bytes()
                info = tarfile.TarInfo(f"{arcname}/{child.relative_to(root).as_posix()}")
                info.size = len(data)
                info.mode = 0o644
                info.mtime = int(time.time())
                archive.addfile(info, io.BytesIO(data))


# The manager.


@dataclass
class _Handle:
    ref: str
    future: Any
    refs: int = 0
    handle: str | None = None
    timer: Any = None
    idle_since: float | None = None


class RsiSandboxManager(SandboxManager):
    """NEL ``SandboxManager`` whose sandboxes are broker envs (I1)."""

    def __init__(self, concurrency: int, cfg: BackendConfig | Mapping | str | os.PathLike, *,
                 broker: AsyncBroker | None = None, layers: Any = None, mirror: Any = None, relay: Any = None,
                 global_env: dict[str, str] | None = None, default_image: str | None = None,
                 image_template: str | None = None) -> None:
        if isinstance(cfg, Mapping):
            cfg = BackendConfig.from_dict(cfg)
        elif not isinstance(cfg, BackendConfig):
            cfg = BackendConfig.from_json(cfg)
        super().__init__(backend="docker", concurrency=concurrency, default_image=default_image,
                         image_template=image_template, global_env=global_env)
        self.cfg = cfg
        self.pins = PinTable.load(cfg.pins_path)
        self.allowed_public: frozenset[str] = frozenset()
        if cfg.network_allowed_path:
            self.allowed_public = load_allowed_ids(cfg.network_allowed_path)
        public = set(cfg.public_verify_ids)
        if cfg.network_grade_path:
            frozen = set(load_public_verify(cfg.network_grade_path))
            if cfg.public_verify_ids and frozen != public:
                raise ValueError("public_verify_ids differ from network-grade.json")
            public = frozen
        outside = sorted(public - self.allowed_public)
        if outside:
            raise ValueError(f"public verify ids outside the approved set: {outside}")
        self.public_verify: frozenset[str] = frozenset(public)
        self.records = Records(cfg.records_dir)
        self.live: dict[str, RsiSandbox] = {}
        self.leaked_envs: set[str] = set()
        self._handles: dict[str, _Handle] = {}
        self._handle_lock: asyncio.Lock | None = None
        self._counts_lock = threading.Lock()
        self.counters: dict[str, Any] = {"env_counts": {}}
        self.broker = broker if broker is not None else AsyncBroker.from_environment(
            threads=cfg.thread_pool, on_event=self._broker_event)
        self.layers = layers if layers is not None else self._default_layers()
        self.mirror = mirror if mirror is not None else self._default_mirror()
        self.relay = relay if relay is not None else self._default_relay()
        # Work copy only (module docstring): the bundled CPython and the per task steps.
        self.work_python: Mapping[str, Any] | None = (cfg.work or {}).get("sandbox_python")
        self._work_python_path: Path | None = None
        self._work_python_lock = threading.Lock()
        self.records.append("sandboxes.jsonl", {"event": "manager", "t": time.time(), "pid": os.getpid(),
                                                "config": cfg.to_dict(), "pins": len(self.pins),
                                                "pending": self.pins.pending()})

    def work_task(self, task: str | None) -> Mapping[str, Any] | None:
        """The ``work.tasks`` entry of a task (Work copy only)."""
        return ((self.cfg.work or {}).get("tasks") or {}).get(task) if task else None

    def work_python_archive(self) -> Path:
        """The bundled CPython archive, checked against its sha256 once per
        process (Work copy only)."""
        with self._work_python_lock:
            if self._work_python_path is None:
                pin = self.work_python or {}
                path = Path(pin.get("path") or "")
                digest = hashlib.sha256()
                try:
                    with open(path, "rb") as stream:
                        for chunk in iter(lambda: stream.read(MIB), b""):
                            digest.update(chunk)
                except OSError as error:
                    raise SandboxInfraError(f"the bundled CPython 3.11 archive is not readable: {error}") from error
                if digest.hexdigest() != pin.get("sha256"):
                    raise SandboxInfraError(f"{path} differs from its pinned sha256")
                self._work_python_path = path
            return self._work_python_path

    # Collaborators: a config that asks for one and cannot load it refuses.
    def _default_layers(self):
        if self.cfg.layers_dir is None:
            if self.cfg.benchmark == "swe":
                raise ValueError("a SWE-V backend needs layers_dir (L_task, L_agent; DESIGN_v3 5.2)")
            return None
        return ModuleLayers(_sibling("layers"), self.cfg.layers_dir)

    def _default_mirror(self):
        if self.cfg.benchmark != "swe":
            return None
        if self.cfg.mirror_dir is None:
            if self.cfg.mode == "gate-swe-online":
                return None
            raise ValueError("an offline SWE-V verify needs mirror_dir (DESIGN_v3 5.6)")
        return ModuleMirror(_sibling("pymirror"), self.cfg.mirror_dir, self.cfg.web_replay_dir)

    def _default_relay(self):
        if not self.cfg.relay:
            return None
        return ModuleRelay(_sibling("relay.channel"))

    # Records.

    def _count(self, name: str, value: int = 1) -> None:
        with self._counts_lock:
            self.counters[name] = self.counters.get(name, 0) + value

    def _event(self, kind: str, sandbox: RsiSandbox, **fields_) -> None:
        if kind == "start":
            key = f"{self.cfg.benchmark}/{sandbox.phase}/{sandbox.network}"
            with self._counts_lock:
                counts = self.counters["env_counts"]
                counts[key] = counts.get(key, 0) + 1
        self.records.append("sandboxes.jsonl", {
            "event": kind, "t": time.time(), "benchmark": self.cfg.benchmark, "mode": self.cfg.mode,
            "task": sandbox.task, "phase": sandbox.phase, "network": sandbox.network,
            "env_id": sandbox.env_id, **fields_})

    def _fault(self, sandbox: RsiSandbox | None, kind: str, detail: str, **fields_) -> None:
        self._count("faults")
        self.records.append("faults.jsonl", {
            "t": time.time(), "kind": kind, "detail": detail[:2000], "benchmark": self.cfg.benchmark,
            "mode": self.cfg.mode, "task": getattr(sandbox, "task", None), "phase": getattr(sandbox, "phase", None),
            "network": getattr(sandbox, "network", None), "env_id": getattr(sandbox, "env_id", None), **fields_})

    def _broker_event(self, record: dict) -> None:
        if record.get("kind") in ("quota_wait", "client_kill"):
            self.records.append("faults.jsonl", {"t": time.time(), "kind": "broker_" + record["kind"], **record})

    def summary(self) -> dict:
        with self._counts_lock:
            counters = json.loads(json.dumps(self.counters))
        return {"pid": os.getpid(), "benchmark": self.cfg.benchmark, "mode": self.cfg.mode,
                "counters": counters, "broker": dict(getattr(self.broker, "counters", {})),
                "live_envs": sorted(self.live), "leaked_envs": sorted(self.leaked_envs),
                "handles": {ref: {"refs": h.refs, "handle": h.handle} for ref, h in self._handles.items()}}

    # Pins and network.

    def pin_for(self, spec: SandboxSpec) -> Pin:
        try:
            pin = self.pins.for_spec(spec.image, spec.env, spec.environment_dir)
        except PinError as error:
            raise SandboxInfraError(str(error)) from error
        if pin.pending:
            raise SandboxInfraError(f"{pin.task}: the derived image is not pinned yet (images.json ref is null); "
                                    "the task is refused until setup/gen_pins.py --derived fills it")
        allowed = ("swe",) if self.cfg.benchmark == "swe" else ("tb", "derived")
        if pin.kind not in allowed:
            raise SandboxInfraError(f"{pin.task}: a {pin.kind} image in a {self.cfg.benchmark} backend")
        return pin

    def network_for(self, phase: str, task: str) -> str:
        """The mode aware network guard."""
        cfg = self.cfg
        if cfg.benchmark == "tb":
            return cfg.agent_network
        if phase == "agent":
            return "none"
        if cfg.mode == "gate-swe-online":
            return "public"
        if task in self.public_verify:
            if task not in self.allowed_public:  # validated at init; kept as a second lock
                raise SandboxInfraError(f"{task}: public verify outside the approved set")
            return "public"
        return cfg.verify_network_default

    # Image handles (B1, B2).

    def _lock(self) -> asyncio.Lock:
        if self._handle_lock is None:
            self._handle_lock = asyncio.Lock()
        return self._handle_lock

    async def _acquire_handle(self, ref: str) -> str:
        loop = asyncio.get_running_loop()
        async with self._lock():
            entry = self._handles.get(ref)
            owner = entry is None
            if owner:
                entry = _Handle(ref=ref, future=loop.create_future())
                self._handles[ref] = entry
            entry.refs += 1
            entry.idle_since = None
            if entry.timer is not None:
                entry.timer.cancel()
                entry.timer = None
        if owner:
            try:
                result = await self.broker.pull(ref, quota_max_sec=self.cfg.quota_wait_sec,
                                                on_quota=self._make_room)
            except BaseException as error:
                async with self._lock():
                    if self._handles.get(ref) is entry:
                        del self._handles[ref]
                if not entry.future.done():
                    entry.future.set_exception(SandboxInfraError(f"pull of {ref} failed: {error}"))
                    entry.future.exception()  # mark retrieved for waiters that never came
                if isinstance(error, (asyncio.CancelledError, KeyboardInterrupt)):
                    raise
                raise SandboxInfraError(f"pull of {ref} failed: {error}") from error
            entry.handle = result.handle
            entry.future.set_result(result.handle)
            self._count("pulls")
            if result.built_template:
                self._count("templates_built")
            self.records.append("sandboxes.jsonl", {"event": "pull", "t": time.time(), "ref": ref,
                                                    "seconds": result.seconds, "built": result.built_template})
            return result.handle
        try:
            return await asyncio.shield(entry.future)
        except BaseException:
            async with self._lock():
                if self._handles.get(ref) is entry:
                    entry.refs -= 1
            raise

    async def _release_handle(self, ref: str) -> None:
        loop = asyncio.get_running_loop()
        async with self._lock():
            entry = self._handles.get(ref)
            if entry is None:
                return
            entry.refs -= 1
            if entry.refs > 0:
                return
            if entry.handle is None:
                return
            if self.cfg.handle_linger_sec <= 0:
                del self._handles[ref]
                release = entry.handle
            else:
                entry.idle_since = time.monotonic()
                entry.timer = loop.call_later(self.cfg.handle_linger_sec,
                                              lambda: asyncio.ensure_future(self._expire(ref, entry)))
                return
        await self._image_release(release)

    async def _expire(self, ref: str, entry: _Handle) -> None:
        async with self._lock():
            if self._handles.get(ref) is not entry or entry.refs > 0:
                return
            del self._handles[ref]
        await self._image_release(entry.handle)

    async def _make_room(self, field_name: str) -> bool:
        """At the handle cap, release this process's idle handles first."""
        if field_name != "image":
            return False
        async with self._lock():
            idle = [h for h in self._handles.values() if h.refs <= 0 and h.handle is not None]
            for entry in idle:
                if entry.timer is not None:
                    entry.timer.cancel()
                del self._handles[entry.ref]
        for entry in idle:
            await self._image_release(entry.handle)
        return bool(idle)

    async def _image_release(self, handle: str) -> None:
        # A just destroyed env can still hold the handle for a moment (busy).
        for attempt in range(20):
            try:
                await self.broker.call("image_release", handle)
                self._count("releases")
                return
            except BrokerError as error:
                if error.code == "busy" and attempt < 19:
                    await asyncio.sleep(min(0.5 * (attempt + 1), 5))
                    continue
                self._fault(None, "image_release", str(error), handle=handle)
                return

    # NEL manager overrides.

    async def _ensure_pulled(self, image: str) -> None:
        """No op: pulls are lazy and reference counted in start and stop
        (review R5; the base would run ``docker`` here)."""
        return None

    async def pre_pull(self, specs: list[SandboxSpec]) -> None:
        """No pulls (450 images would exceed the session's handle cap); every
        spec must resolve to a pin."""
        for spec in specs or ():
            try:
                self.pins.for_spec(spec.image, spec.env, spec.environment_dir)
            except PinError as error:
                raise SandboxInfraError(str(error)) from error

    async def provision(self, requests) -> None:
        """No builds: every requested image must belong to a pinned task.
        Pending derived pins are reported here and refused per trial."""
        for request in requests or ():
            for item in getattr(request, "specs", ()):
                task_dir = (getattr(item, "source", None) or {}).get("task_dir")
                env_dir = str(PurePosixPath(task_dir) / "environment") if task_dir else None
                try:
                    pin = self.pins.for_spec(item.image, {}, env_dir)
                except PinError as error:
                    raise SandboxInfraError(f"provision: {error}") from error
                if pin.pending:
                    self._fault(None, "pending_pin", f"{pin.task}: derived image not pinned; trials refused")

    def get_transfer_strategy(self):
        from nemo_evaluator.sandbox.transfer import SandboxExecTransfer

        return SandboxExecTransfer()

    def _create(self, spec: SandboxSpec) -> RsiSandbox:
        return RsiSandbox(spec, self)

    async def shutdown(self) -> None:
        await super().shutdown()
        for sandbox in list(getattr(self, "live", {}).values()):
            try:
                await sandbox.stop()
            except Exception:  # noqa: BLE001
                pass
        async with self._lock():
            entries = list(self._handles.values())
            self._handles.clear()
        for entry in entries:
            if entry.timer is not None:
                entry.timer.cancel()
            if entry.handle is not None:
                await self._image_release(entry.handle)
        self.records.write(f"backend-{os.getpid()}.json", self.summary())

    def _sync_cleanup(self) -> None:
        """atexit and signals: destroy this process's envs and release its
        handles with plain synchronous client calls (no subprocess)."""
        broker = getattr(self, "broker", None)
        client = getattr(broker, "client", None)
        if client is None:
            return
        envs = list(getattr(self, "live", {})) + list(getattr(self, "leaked_envs", ()))
        for env_id in envs:
            for _ in range(5):
                try:
                    client.env_destroy(env_id)
                    break
                except Exception as error:  # noqa: BLE001
                    if getattr(error, "code", None) != "busy":
                        break
                    time.sleep(0.5)
        if hasattr(self, "live"):
            self.live.clear()
            self.leaked_envs.clear()
        handles = [h.handle for h in getattr(self, "_handles", {}).values() if h.handle]
        for handle in handles:
            for _ in range(5):
                try:
                    client.image_release(handle)
                    break
                except Exception as error:  # noqa: BLE001
                    if getattr(error, "code", None) != "busy":
                        break
                    time.sleep(0.5)
        if hasattr(self, "_handles"):
            self._handles.clear()
        self._active.clear()

    def _signal_handler(self, signum: int, frame: Any) -> None:
        logger.info("signal %d: destroying this process's sandboxes", signum)
        self._sync_cleanup()
        raise KeyboardInterrupt()
