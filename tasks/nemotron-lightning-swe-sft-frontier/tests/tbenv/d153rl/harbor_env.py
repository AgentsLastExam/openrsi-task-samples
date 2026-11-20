"""The d153 Harbor environment: Harbor 0.23.0 trials in RSI-Harness broker sandboxes.

AutoEnvScaling selects it with ``harbor_env = "d153"`` (the d153 patch of its
``sandbox/harbor_e2b.py`` maps that name to ``IMPORT_PATH``); Harbor also takes
the import path directly (``harbor run -e d153rl.harbor_env:D153BrokerEnvironment``).
One trial environment is one broker env with one service, on the sandbox
backend of the phase's grant (E2B or Daytona), reached only through the
broker client of ``d153nel.broker`` (the endpoint the harness binds into the
process, ``RSI_SANDBOX_*``). Nothing here holds a provider key.

What the environment does (V3_PLAN.md, WP-v3-3 and the Judge design):

* Image. The task's ``docker_image`` must be pinned by sha256 digest (Work
  pulls only through the operator image gate, which serves digests); a task
  that only has a Dockerfile is refused, since the broker builds no images on
  Daytona. Pulls are counted per image in this process and released after a
  linger, so the verifier and the next trial of the same image reuse a
  handle.
* Shape, checked before anything is created. Every sandbox gets the phase
  shape (default 4 vCPU, 8192 MiB, 10240 MiB disk), which must not exceed the
  provider ceiling (default the same: Daytona clamps any larger request
  silently, measured 2026-10-30) nor the grant's per container limits. A task
  that asks for more than the phase shape is refused (``oversize = "refuse"``,
  the default) or run at the phase shape with a record (``"clamp"``), never
  silently. Daytona sizes in whole vCPUs and GiB, so requests round up first.
* Stop. ``stop(delete)`` destroys the broker env whatever ``delete`` says, so
  a trial holds one sandbox at a time (Harbor's single step trial stops the
  agent's environment before a separate verifier starts) and a stopped trial
  never keeps one.
* Capacity. A live limit of the grant (``max_envs_live`` and the others)
  refusing a create is waited on here with backoff from 1 to 5 s, at most
  ``quota_wait_sec`` (a pull or a start waits in the broker client,
  ``wait_quota``). A provider capacity refusal (``quota`` with field
  ``provider_capacity``, the bundled harness's typed refusal since b30cbe3)
  and a rolled back create refusal (``infrastructure`` on ``spec``, "rolled
  back, nothing remains", which the harness still answers for a refusal it
  does not prove to be capacity, and which can be the provider's quota) are
  waited on with backoff from 5 to 60 s, at most ``capacity_wait_sec``
  (900 s) in all; nothing was made, so a retry is safe.
* Start budget. Harbor cancels ``start`` after the task's environment build
  timeout (``[environment] build_timeout_sec``, 600 s by default; the
  AutoEnvScaling runner sets 1200 s). Every wait of a start (the pull's and
  the create's quota waits, the capacity wait, the start and ready waits)
  ends ``start_reserve_sec`` (180 s, for the probe, the Pi layer and the
  relay) before that budget, with a ``CapacityTimeout`` that names it, so a
  ``capacity_wait_sec`` longer than the budget allows is cut, recorded, not
  silently cancelled. ``start_budget_sec`` sets the budget when the build
  timeout is not the one Harbor applies (a timeout multiplier).
* Cancellation. A create, an exec start or a pull that is still running at
  the broker when its caller is cancelled (Harbor's build or agent timeout)
  is finished in a shielded task: the sandbox it made is destroyed, the exec
  it started is killed (``exec_kill`` of its process group, also when the
  exec was already running) and the image handle it got is released, so a
  cancelled trial leaves nothing live and a timed out agent command cannot
  write under a verifier that runs in the same sandbox.
* Environment and directory. One probe exec at start reads the environment
  the broker gives an exec as root (the image's ``Env``, which the bundled
  broker applies again to every process), the shell, the cgroup CPU limit,
  the CPU count, the libc and the tools. The account variables of that root
  exec (``HOME``, ``USER``, ``LOGNAME``, ``MAIL``, ``HOSTNAME``) and the
  sandbox daemon's own (``E2B_*``, ``DAYTONA_*``) are dropped, so the broker sets the
  exec user's own ``HOME`` (a pinned ``image_env`` value is kept). Every exec
  then carries, lowest precedence first, the CPU variables, that
  environment (pinned values given as ``image_env`` override and are
  checked), and Harbor's own environment (task env, persistent env, the
  exec's), and runs in the exec's directory, else the task's ``workdir``,
  else the image's ``WorkingDir`` (``image_workdir`` or the pull's image
  view), else ``/``. A numeric user is sent as its decimal string.
* Broker threads. Every environment of the process shares one broker client
  whose thread pool holds ``broker_threads`` (384) calls at once; a running
  trial keeps about two of them in 25 s long polls (its exec and its relay),
  so size it at three or more per trial running at once.
* CPU count. ``nproc`` reads 48 in a 4 vCPU Daytona sandbox, so tools that
  size themselves by the visible CPUs oversubscribe; an E2B sandbox is a VM
  whose ``nproc`` is its vCPUs, with no root ``cpu.max`` and ``max`` in its
  ``/user`` cgroup (MEASURED 2026-11-07). The count is the
  smallest of the phase shape's vCPUs, the cgroup limit (the tightest
  ``cpu.max`` of the exec's own cgroup and its ancestors, or
  ``cpu.cfs_quota_us``) and ``nproc``, exported on every exec as
  ``OMP_NUM_THREADS`` (GNU ``nproc`` honours it), ``PYTHON_CPU_COUNT``
  (Python 3.13 and later) and ``PYTEST_XDIST_AUTO_NUM_WORKERS``. A value the
  image or the task sets itself wins; a tool that reads the CPUs another way
  escapes it.
* Network. ``network = "none"`` (Work's grant): every sandbox has network
  none whatever the task declares, and a policy change between phases is
  recorded and stays none. ``network = "task"`` (the Judge): Harbor's policy
  maps to the broker's ``none`` or ``public``; an allowlist, or phases with
  different modes, are refused. ``blocked_hosts`` (a public sandbox only) are
  written to ``/etc/hosts`` best effort: Daytona has no deny rule.
* Pi and the relay, in the agent's sandbox (Harbor's ``...__env`` session,
  not a separate verifier's). The Pi runtime layer (Node.js and Pi as pinned
  files, ``/opt/d153/pi-layer``, checked by sha256 against its record) is
  unpacked at the file system root, and its ``node`` and ``pi`` must report
  the pinned versions; an image whose libc the layer cannot run on (musl, or
  glibc before 2.28) is refused with a clear error before the agent's
  installer could reach for the network. With ``model_url`` set, relayd runs
  in the sandbox (on the image's ``/opt/miniconda3/bin/python3.11``, else the
  pinned standalone CPython 3.11 of ``bootstrap.json``) and the agent calls
  ``pi_base_url()`` (``http://127.0.0.1:<relay_port>/s/<relay_sid><path>``),
  which ``modelrelay`` carries to the model server (only its model
  endpoints, ``relay_endpoints``).

Settings come from defaults, then the JSON file named by ``D153_HARBOR_ENV``
(or the ``d153_config`` kwarg), then the ``d153`` kwarg (a mapping), and the
``sandbox_timeout_sec`` kwarg AutoEnvScaling passes sets the env lifetime.
Nothing here imports Harbor at module import: ``D153BrokerEnvironment`` is
built on first access (PEP 562), so the core is testable without Harbor and
an import path lookup still finds the class.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import os
import re
import shlex
import tarfile
import tempfile
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field, fields, replace
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Mapping, Protocol

try:  # the package (d153rl.harbor_env) and a file loaded by path both work
    from . import modelrelay
except ImportError:  # loaded by path (the tests): the sibling file by path too
    def _sibling():
        import importlib.util
        import sys

        name = "d153rl_modelrelay"
        if name not in sys.modules:
            spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name("modelrelay.py"))
            module = importlib.util.module_from_spec(spec)
            sys.modules[name] = module
            spec.loader.exec_module(module)
        return sys.modules[name]

    modelrelay = _sibling()

LOG = logging.getLogger("d153rl.harbor_env")

IMPORT_PATH = "d153rl.harbor_env:D153BrokerEnvironment"
ENVIRONMENT_TYPE = "d153"
HARBOR_SERIES = "0.23."  # the Harbor release this class is written against
PINNED_IMAGE_RE = re.compile(r"^[a-z0-9][a-z0-9.\-]*(?::[0-9]+)?/[a-z0-9._/\-]+@sha256:[0-9a-f]{64}$")
CONFIG_ENV = "D153_HARBOR_ENV"
SANDBOX_PYTHON_ENV = "D153_SANDBOX_PYTHON"
LIFETIME_KWARG = "sandbox_timeout_sec"  # AutoEnvScaling's trial lifetime kwarg (harbor_e2b.LIFETIME_KWARG)

SERVICE = "main"
KEEPALIVE = ["sleep", "infinity"]
D153_DIR = "/opt/d153"
RUN_DIR = f"{D153_DIR}/run"
STAGE_DIR = f"{D153_DIR}/stage"
RELAYD = f"{D153_DIR}/relayd.py"
PY311 = "/opt/miniconda3/bin/python3.11"
PYTHON_DIR = f"{D153_DIR}/python311"
BUNDLED_PYTHON = f"{PYTHON_DIR}/bin/python3.11"
PI_LAYER_ARCHIVE = Path("/opt/d153/pi-layer/pi-layer.tar.gz")
PI_NODE_GLIBC = (2, 28)
CPU_VARS = ("OMP_NUM_THREADS", "PYTHON_CPU_COUNT", "PYTEST_XDIST_AUTO_NUM_WORKERS")
SHELL_SET_VARS = frozenset({"_", "PWD", "OLDPWD", "SHLVL"})
# Set for the probe's root exec, not by the image: an exec as another user
# must get that user's HOME from the broker, which sets it only when the
# environment it is given has none.
ACCOUNT_VARS = frozenset({"HOME", "USER", "LOGNAME", "MAIL", "HOSTNAME"})
# The sandbox daemon's own variables: E2B's envd sets E2B_SANDBOX, E2B_SANDBOX_ID,
# E2B_TEMPLATE_ID and E2B_EVENTS_ADDRESS in every exec (MEASURED 2026-11-07); DAYTONA_ is INFERRED.
DAEMON_PREFIXES = ("DAYTONA_", "E2B_")
# The live limits of a grant that free up as other sandboxes end (d153nel.broker.LIVE_QUOTAS).
LIVE_QUOTAS = frozenset({"max_envs_live", "max_containers_live", "max_cpus_live", "max_memory_mb_live",
                         "max_swap_mb_live", "max_disk_mb_live", "max_execs_running", "max_jobs_running"})
QUOTA_RETRY = (1.0, 5.0)
# An exec request the broker refuses with ``invalid`` on one of these fields
# means the sandbox is gone; on any other field, a bad argument.
_GONE_FIELDS = frozenset({None, "env_id", "env", "service"})
NETWORK_MODES = ("none", "task")
OVERSIZE = ("refuse", "clamp")
ROLES = ("agent", "verifier")
COMMAND_CAP = 64 * 1024        # the broker's argv plus env limit (sandbox_exec.py)
CONTROL_LIMIT = 120 * 1024     # under the client's 128 KiB JSON control request
HOST_RE = re.compile(r"^(?=.{1,253}$)[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$")
_PROBE_MARK = "\x01D153E\x01"
PROBE_SCRIPT = (
    'b=; IFS=:; for d in $PATH; do [ -n "$d" ] || continue; '
    'if [ -f "$d/bash" ] && [ -x "$d/bash" ]; then b="$d/bash"; break; fi; done; unset IFS; '
    'echo "bash=$b"; '
    # cgroup v2: cpu.max of the exec's own cgroup and of each ancestor (the
    # namespace root in a container; /user and the root in an E2B VM).
    'p=$(sed -n "s/^0:://p" /proc/self/cgroup 2>/dev/null); while :; do f="/sys/fs/cgroup${p%/}/cpu.max"; '
    'if [ -r "$f" ]; then echo "cpu.max=$(cat "$f") ${p:-/}"; fi; case "$p" in ""|/) break;; esac; '
    'p="${p%/*}"; done; '
    'if [ -r /sys/fs/cgroup/cpu/cpu.cfs_quota_us ]; then '
    'echo "cfs=$(cat /sys/fs/cgroup/cpu/cpu.cfs_quota_us) $(cat /sys/fs/cgroup/cpu/cpu.cfs_period_us 2>/dev/null)"; fi; '
    'n=$(env -u OMP_NUM_THREADS -u OMP_THREAD_LIMIT nproc 2>/dev/null || getconf _NPROCESSORS_ONLN 2>/dev/null); '
    'echo "nproc=$n"; '
    'echo "glibc=$(getconf GNU_LIBC_VERSION 2>/dev/null)"; '
    'for f in /lib/ld-musl-*; do [ -e "$f" ] && echo "musl=1"; break; done; '
    'command -v tar >/dev/null 2>&1 && echo "tar=1"; '
    'command -v gzip >/dev/null 2>&1 && echo "gzip=1"; '
    f'if [ -x {PY311} ] && {PY311} -I -S -c pass >/dev/null 2>&1; then echo "py311=1"; fi; '
    "printf '\\001D153E\\001'; exec cat /proc/self/environ"
)
# A staged command: read back byte for byte (trailing newlines kept), remove
# the file, then run the same ``<shell> -c <command>``. $1 file, $2 shell.
STAGED_WRAPPER = 'c=$(cat "$1"; printf x); rm -f "$1"; exec "$2" -c "${c%x}"'
# The bundled harness's answer to a create the provider refused (rolled back):
# it carries no reason, and the provider's quota is one of them.
_ROLLED_BACK = re.compile(r"rolled back.*nothing remains", re.IGNORECASE | re.DOTALL)
_GONE = re.compile(r"not found|no such env|unknown env", re.IGNORECASE)


# Errors.


class D153EnvError(RuntimeError):
    """A d153 environment failure (Harbor records it as the trial's exception)."""


class ShapeRefused(ValueError):
    """The task or the grant asks for more than a sandbox gets (before any create)."""


class NetworkRefused(ValueError):
    """A network policy this environment cannot enforce."""


class CapacityTimeout(D153EnvError):
    """The provider had no capacity within ``capacity_wait_sec``."""


class LayerRefused(D153EnvError):
    """The Pi layer cannot run in this image (its libc); not a transient fault."""


class ExecLost(D153EnvError):
    """The broker lost an exec or the sandbox ended under it."""


# Settings.


@dataclass(frozen=True)
class Shape:
    """vCPUs, MiB of memory, MiB of disk."""

    cpus: int
    memory_mb: int
    disk_mb: int

    def rounded(self) -> "Shape":
        """As a provider that sizes in whole vCPUs and GiB counts it."""
        return Shape(max(1, math.ceil(self.cpus)), max(1, math.ceil(self.memory_mb / 1024)) * 1024,
                     max(1, math.ceil(self.disk_mb / 1024)) * 1024)

    def within(self, other: "Shape") -> bool:
        return self.cpus <= other.cpus and self.memory_mb <= other.memory_mb and self.disk_mb <= other.disk_mb


CEILING = Shape(4, 8192, 10240)   # the Daytona organization's per sandbox ceiling (measured 2026-10-30)


@dataclass(frozen=True)
class EnvSettings:
    """What the environment needs besides the task (see the module docstring)."""

    network: str = "none"
    model_url: str | None = None
    relay_mode: str = "strip"
    relay_port: int = modelrelay.DEFAULT_PORT
    relay_sid: str = modelrelay.DEFAULT_SID
    relay_ready_sec: float = 120.0
    relay_endpoints: tuple = modelrelay.ENDPOINTS
    cpus: int = CEILING.cpus
    memory_mb: int = CEILING.memory_mb
    disk_mb: int = CEILING.disk_mb
    ceiling: tuple = (CEILING.cpus, CEILING.memory_mb, CEILING.disk_mb)
    oversize: str = "refuse"
    lifetime_sec: float = 21600.0
    capacity_wait_sec: float = 900.0
    capacity_retry: tuple = (5.0, 60.0)
    quota_wait_sec: float = 3600.0
    start_budget_sec: float | None = None
    start_reserve_sec: float = 180.0
    start_attempts: int = 3
    broker_threads: int = 384
    handle_linger_sec: float = 600.0
    pi_layer: str | None = "auto"
    sandbox_python: str | None = "auto"
    blocked_hosts: tuple = ()
    image_env: tuple | None = None
    image_workdir: str | None = None
    cpu_env: bool = True
    records: str | None = None

    @property
    def shape(self) -> Shape:
        return Shape(int(self.cpus), int(self.memory_mb), int(self.disk_mb))

    @property
    def ceiling_shape(self) -> Shape:
        return Shape(*(int(v) for v in self.ceiling))

    @property
    def route(self) -> "modelrelay.ModelRoute | None":
        return None if not self.model_url else modelrelay.ModelRoute.parse(self.model_url, self.relay_mode,
                                                                           self.relay_endpoints)

    def validate(self) -> "EnvSettings":
        problems = []
        if self.network not in NETWORK_MODES:
            problems.append(f"network must be one of {NETWORK_MODES}")
        if self.oversize not in OVERSIZE:
            problems.append(f"oversize must be one of {OVERSIZE}")
        if len(tuple(self.ceiling)) != 3 or len(tuple(self.capacity_retry)) != 2:
            problems.append("ceiling is [cpus, memory_mb, disk_mb] and capacity_retry [first, longest] seconds")
        for name in ("cpus", "memory_mb", "disk_mb", "start_attempts", "broker_threads"):
            value = getattr(self, name)
            if type(value) is not int or value < 1:
                problems.append(f"{name} must be a positive integer")
        for name in ("lifetime_sec", "capacity_wait_sec", "quota_wait_sec", "relay_ready_sec"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not value > 0:
                problems.append(f"{name} must be a positive number")
        if self.start_budget_sec is not None and (isinstance(self.start_budget_sec, bool) or not isinstance(
                self.start_budget_sec, (int, float)) or not self.start_budget_sec > 0):
            problems.append("start_budget_sec must be a positive number or null")
        for name in ("handle_linger_sec", "start_reserve_sec"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
                problems.append(f"{name} must be a number of seconds, 0 or more")
        if type(self.broker_threads) is int and self.broker_threads < 8:
            problems.append("broker_threads must be at least 8")
        for host in self.blocked_hosts:
            if not isinstance(host, str) or not HOST_RE.fullmatch(host):
                problems.append(f"blocked_hosts: {host!r} is not a host name")
        if self.image_env is not None and not all(isinstance(e, str) and "=" in e and not e.startswith("=")
                                                  for e in self.image_env):
            problems.append("image_env must be a list of NAME=value strings")
        if self.image_workdir is not None and not str(self.image_workdir).startswith("/"):
            problems.append("image_workdir must be absolute")
        if problems:
            raise ValueError("d153 environment settings: " + "; ".join(problems))
        try:
            modelrelay.check_session(self.relay_port, self.relay_sid)
            _ = self.route
        except modelrelay.RelayConfigError as error:
            raise ValueError(f"d153 environment settings: {error}") from None
        if not self.shape.rounded().within(self.ceiling_shape):
            raise ShapeRefused(f"the phase shape {asdict(self.shape)} exceeds the provider ceiling "
                               f"{asdict(self.ceiling_shape)}; the provider would run it smaller without saying so")
        return self

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any], base: "EnvSettings | None" = None) -> "EnvSettings":
        if not isinstance(data, Mapping):
            raise ValueError("d153 environment settings must be a JSON object")
        known = {f.name for f in fields(cls)}
        unknown = sorted(set(data) - known)
        if unknown:
            raise ValueError(f"d153 environment settings: unknown keys {unknown}")
        values = dict(data)
        for key in ("ceiling", "capacity_retry", "blocked_hosts", "relay_endpoints"):
            if key in values and values[key] is not None:
                values[key] = tuple(values[key])
        if values.get("image_env") is not None:
            values["image_env"] = tuple(values["image_env"])
        return replace(base or cls(), **values)

    @classmethod
    def load(cls, spec: Mapping[str, Any] | None = None, path: str | os.PathLike | None = None,
             lifetime: Any = None, environ: Mapping[str, str] | None = None) -> "EnvSettings":
        environ = os.environ if environ is None else environ
        settings = cls()
        path = path or environ.get(CONFIG_ENV)
        if path:
            with open(path, encoding="utf-8") as stream:
                settings = cls.from_mapping(json.load(stream), settings)
        if spec:
            settings = cls.from_mapping(spec, settings)
        if lifetime not in (None, ""):
            settings = replace(settings, lifetime_sec=float(lifetime))
        return settings.validate()


def pinned_image(image: str | None) -> str:
    """The task's image if it is pinned by digest (Work's sandboxes pull only
    through the operator image gate, which serves digests); else ValueError."""
    if not image or not PINNED_IMAGE_RE.fullmatch(image):
        raise ValueError(f"the d153 environment needs a docker_image pinned by sha256 digest, got {image!r}")
    return image


def check_shape(requested: tuple, settings: EnvSettings) -> tuple[Shape, list[str]]:
    """The shape a sandbox runs at for a task's request ``(cpus, memory_mb,
    storage_mb)`` (None: not asked), and what was clamped; ShapeRefused when
    the request exceeds the phase shape and ``oversize`` is ``refuse``."""
    phase = settings.shape
    want = [v for v in requested]
    clamped = []
    for index, (name, unit) in enumerate((("cpus", 1), ("memory_mb", 1024), ("storage_mb", 1024))):
        value = want[index]
        if value is None:
            continue
        rounded = max(1, math.ceil(float(value) / unit)) * unit
        limit = (phase.cpus, phase.memory_mb, phase.disk_mb)[index]
        if rounded > limit:
            clamped.append(f"{name} {value} > {limit}")
    if clamped and settings.oversize == "refuse":
        raise ShapeRefused("the task asks for more than a d153 sandbox gets ("
                           + ", ".join(clamped) + f"; every sandbox runs at {asdict(phase)}, the provider "
                           "ceiling); lower the request or set oversize = \"clamp\" to run it at that shape")
    return phase, clamped


def grant_problems(capabilities: Mapping[str, Any] | None, settings: EnvSettings, network: str) -> list[str]:
    """What in the phase's env grant (``env_grant`` of ``capabilities()``) the environment cannot use."""
    if not isinstance(capabilities, Mapping):
        return ["the broker offers no env grant to this phase"]
    problems = []
    if network not in (capabilities.get("network") or ()):
        problems.append(f"network {network!r} is not granted (granted: {capabilities.get('network')})")
    limits = capabilities.get("limits") or {}
    shape = settings.shape
    for key, value in (("cpus_per_container", shape.cpus), ("memory_mb_per_container", shape.memory_mb),
                       ("disk_mb_per_container", shape.disk_mb)):
        limit = limits.get(key)
        if limit is not None and value > limit:
            problems.append(f"the phase shape's {key.split('_per_')[0]} {value} exceeds the grant's {limit}")
    if not capabilities.get("pull", True):
        problems.append("the grant allows no image pulls")
    return problems


def is_capacity_refusal(error: BaseException) -> str | None:
    """``"provider_capacity"`` for the bundled harness's typed capacity
    refusal, ``"refused"`` for its rolled back create refusal (which may still
    be the provider's quota), else None. Neither made anything."""
    code, field_name = getattr(error, "code", None), getattr(error, "field", None)
    if code == "quota" and field_name == "provider_capacity":
        return "provider_capacity"
    if code == "infrastructure" and field_name in (None, "spec") and _ROLLED_BACK.search(str(error)):
        return "refused"
    return None


# Probe parsing.


def parse_environ(data: bytes) -> dict[str, str]:
    env: dict[str, str] = {}
    for item in data.split(b"\0"):
        if not item or b"=" not in item:
            continue
        key, _, value = item.partition(b"=")
        env[key.decode("utf-8", "surrogateescape")] = value.decode("utf-8", "surrogateescape")
    return env


def parse_probe(stdout: bytes) -> tuple[dict[str, str], dict[str, str]]:
    """``(facts, environment)`` of the probe's output."""
    mark = _PROBE_MARK.encode()
    if mark not in stdout:
        raise D153EnvError("the sandbox probe printed no environment")
    head, _, env_part = stdout.rpartition(mark)
    facts = {}
    limits = []
    for line in head.decode("utf-8", "replace").splitlines():
        key, sep, value = line.partition("=")
        if sep and key == "cpu.max":
            limits.append(value.strip())
        elif sep and key in ("bash", "cfs", "nproc", "glibc", "musl", "tar", "gzip", "py311"):
            facts[key] = value.strip()
    if limits:
        # The tightest of the exec's cgroup and its ancestors ("<quota> <period> <cgroup>").
        facts["cpu.max"] = min(limits, key=lambda v: cgroup_cpus({"cpu.max": v}) or math.inf)
    return facts, parse_environ(env_part)


def cgroup_cpus(facts: Mapping[str, str]) -> float | None:
    """The cgroup CPU limit in CPUs (cgroup v2 ``cpu.max``, else v1 CFS), None when unlimited or unread."""
    for key in ("cpu.max", "cfs"):
        parts = (facts.get(key) or "").split()[:2]   # cpu.max may name its cgroup third
        if len(parts) == 2 and parts[0] not in ("max", "-1"):
            try:
                quota, period = int(parts[0]), int(parts[1])
            except ValueError:
                continue
            if quota > 0 and period > 0:
                return quota / period
    return None


def cpu_count(facts: Mapping[str, str], shape_cpus: int) -> tuple[int, str]:
    """The CPUs a sandbox's tools should use, and which bound set it."""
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


def libc_problem(facts: Mapping[str, str]) -> str | None:
    """Why the Pi layer's Node.js (glibc 2.28 or later) cannot run here, or None
    when nothing in the probe says so."""
    if facts.get("musl"):
        return "the image uses musl libc"
    match = re.search(r"(\d+)\.(\d+)", facts.get("glibc") or "")
    if match and (int(match.group(1)), int(match.group(2))) < PI_NODE_GLIBC:
        return f"the image has glibc {match.group(1)}.{match.group(2)}"
    return None


def cpu_environment(count: int) -> dict[str, str]:
    return {name: str(count) for name in CPU_VARS}


def hosts_block_command(hosts: tuple) -> str:
    lines = ["# d153: hosts blocked best effort (the provider has no deny rule)"]
    for host in hosts:
        lines += [f"0.0.0.0 {host}", f":: {host}"]
    return "printf '%s\\n' " + " ".join(shlex.quote(line) for line in lines) + " >> /etc/hosts"


def argv_bytes(argv: list[str], env: Mapping[str, str]) -> int:
    return sum(len(a.encode("utf-8", "surrogateescape")) for a in argv) + sum(
        len(k.encode()) + len(v.encode("utf-8", "surrogateescape")) for k, v in env.items())


def control_bytes(argv: list[str], env: Mapping[str, str]) -> int:
    return len(json.dumps({"argv": list(argv), "env": dict(env)}, separators=(",", ":")))


def _strict_utf8(text: str) -> bool:
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


# Process wide state: the broker client, image handles, checked archives.


class _Checked:
    """Archives checked by sha256 once per process (keyed by path, size and mtime)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._seen: dict = {}

    def check(self, path: Path, sha256: str, what: str) -> Path:
        stat = path.stat()
        key = (str(path), stat.st_size, stat.st_mtime_ns, sha256)
        with self._lock:
            if key in self._seen:
                return path
        got = sha256_file(path)
        if got != sha256:
            raise D153EnvError(f"{what} {path} has sha256 {got}, its record says {sha256}")
        with self._lock:
            self._seen[key] = True
        return path


CHECKED = _Checked()
_BROKER: Any = None
_BROKER_LOCK = threading.Lock()
# Cleanup tasks that must outlive a cancelled caller (kept referenced until done).
_CLEANUPS: set = set()


def spawn(coro) -> asyncio.Task:
    """``coro`` as a task kept referenced until it ends."""
    task = asyncio.ensure_future(coro)
    _CLEANUPS.add(task)
    task.add_done_callback(_CLEANUPS.discard)
    return task


async def finish(coro) -> Any:
    """Await ``coro`` in its own task; a cancelled caller leaves it running to
    its end (a cleanup that must not stop half way), then re-raises."""
    return await asyncio.shield(spawn(coro))


def set_broker(broker: Any) -> None:
    """Use ``broker`` (an ``AsyncBroker`` like object) for every environment of
    this process; None goes back to the endpoint the harness bound (tests)."""
    global _BROKER
    with _BROKER_LOCK:
        _BROKER = broker
    HANDLES.clear()
    _CAPABILITIES.clear()


def shared_broker(threads: int = EnvSettings.broker_threads) -> Any:
    """The process's ``d153nel.broker.AsyncBroker`` on the bound endpoint,
    with ``threads`` calls at once (the first caller's count)."""
    global _BROKER
    with _BROKER_LOCK:
        if _BROKER is None:
            broker_module = modelrelay.import_d153nel("broker")
            _BROKER = broker_module.AsyncBroker.from_environment(threads=threads)
        else:
            have = getattr(getattr(_BROKER, "_pool", None), "_max_workers", None)
            if have is not None and have < threads:
                LOG.warning("d153 broker client has %s threads, %s were asked for (the first caller's count "
                            "stays)", have, threads)
        return _BROKER


@dataclass
class _Image:
    handle: str | None = None
    view: dict = field(default_factory=dict)
    users: int = 0
    pulling: Any = None
    expiry: Any = None


class Handles:
    """Image handles counted per reference in this process, released after a
    linger. The state is kept per event loop (a process that runs Harbor under
    more than one ``asyncio.run`` gets fresh state on the new loop, and the
    handles left idle on a closed loop are released there)."""

    def __init__(self) -> None:
        self._loops: dict = {}

    def clear(self) -> None:
        self._loops.clear()

    @property
    def _images(self) -> dict[str, _Image]:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:  # outside a loop (a check from a test): nothing is held there
            return {}
        images = self._loops.get(loop)
        if images is None:
            images = self._loops[loop] = {}
        return images

    def _stale(self) -> list[str]:
        """Idle handles of closed loops (their timers went with the loop), forgotten here."""
        handles = []
        for loop in [l for l in self._loops if l.is_closed()]:
            for entry in self._loops.pop(loop).values():
                if entry.handle and not entry.users:
                    handles.append(entry.handle)
        return handles

    def _entry(self, ref: str) -> _Image:
        images = self._images
        entry = images.get(ref)
        if entry is None:
            entry = images[ref] = _Image()
        return entry

    async def acquire(self, broker, ref: str, *, quota_max_sec: float, on_event=None,
                      linger_sec: float = 0.0) -> _Image:
        for handle in self._stale():
            await self._release_handle(broker, handle)
        entry = self._entry(ref)
        while True:
            if entry.expiry is not None:
                entry.expiry.cancel()
                entry.expiry = None
            if entry.handle is not None:
                entry.users += 1
                return entry
            if entry.pulling is None:
                entry.pulling = asyncio.ensure_future(self._pull_into(broker, ref, entry, quota_max_sec, on_event))
            pulling = entry.pulling
            try:
                await asyncio.shield(pulling)
            except asyncio.CancelledError:
                if not pulling.done():   # the pull goes on; its handle is released if nobody takes it
                    pulling.add_done_callback(lambda _: self._idle(broker, ref, entry, linger_sec))
                raise

    async def _pull_into(self, broker, ref: str, entry: _Image, quota_max_sec: float, on_event) -> None:
        try:
            entry.handle, entry.view = await self._pull(broker, ref, quota_max_sec)
        finally:
            entry.pulling = None
        if on_event is not None:
            on_event("pull", image=ref, handle=entry.handle, workdir=entry.view.get("workdir"))

    async def _pull(self, broker, ref: str, quota_max_sec: float) -> tuple[str, dict]:
        job_id = await broker.call("image_pull", ref, "missing", wait_quota=True, quota_max_sec=quota_max_sec,
                                   on_quota=self.make_room_for(broker))
        offset, view = 0, {}
        while True:
            view = await broker.call("job_wait", job_id, offset, 25)
            offset = view.get("next_offset", offset)
            if view.get("state") not in ("queued", "running") and not view.get("log"):
                break
        if view.get("state") != "succeeded":
            raise D153EnvError(f"image pull of {ref}: {view.get('state')}: {view.get('error')}")
        image = (view.get("result") or {}).get("image") or {}
        if not image.get("handle"):
            raise D153EnvError(f"image pull of {ref}: no handle in the job result")
        return image["handle"], dict(image)

    def make_room_for(self, broker):
        async def make_room(field_name: str) -> bool:
            if field_name != "image":
                return False
            idle = [ref for ref, entry in self._images.items() if entry.users == 0 and entry.handle]
            for ref in idle:
                await self._release_now(broker, ref)
            return bool(idle)
        return make_room

    def _idle(self, broker, ref: str, entry: _Image, linger_sec: float) -> None:
        """A handle nobody holds: released after ``linger_sec`` unless an acquire takes it first."""
        if entry.users or entry.handle is None or entry.expiry is not None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:  # pragma: no cover (a callback runs on its loop)
            return
        entry.expiry = loop.call_later(max(0.0, float(linger_sec)), lambda: spawn(self._expire(broker, ref, entry)))

    async def release(self, broker, ref: str, linger_sec: float) -> None:
        entry = self._images.get(ref)
        if entry is None or entry.users <= 0:
            return
        entry.users -= 1
        if entry.users or entry.handle is None:
            return
        if linger_sec <= 0:
            await self._release_now(broker, ref)
            return
        self._idle(broker, ref, entry, linger_sec)

    async def _expire(self, broker, ref: str, entry: _Image) -> None:
        entry.expiry = None
        if self._images.get(ref) is entry and entry.users == 0:
            await self._release_now(broker, ref)

    async def _release_now(self, broker, ref: str) -> None:
        entry = self._images.get(ref)
        if entry is None or entry.users or not entry.handle:
            return
        handle, entry.handle, entry.view = entry.handle, None, {}
        if entry.expiry is not None:
            entry.expiry.cancel()
            entry.expiry = None
        await self._release_handle(broker, handle)

    @staticmethod
    async def _release_handle(broker, handle: str) -> None:
        try:
            await broker.call("image_release", handle)
        except Exception as error:  # noqa: BLE001 (the session's end releases it anyway)
            LOG.warning("image_release %s: %s", handle, error)

    def users(self, ref: str) -> int:
        entry = self._images.get(ref)
        return 0 if entry is None else entry.users

    def handle(self, ref: str) -> str | None:
        entry = self._images.get(ref)
        return None if entry is None else entry.handle


HANDLES = Handles()
_CAPABILITIES: dict = {}


def env_grant(capabilities: Any) -> Mapping[str, Any] | None:
    """The phase's env grant in the broker's ``capabilities()`` answer (its
    ``environments`` table: network, pull, limits), or None when it offers none."""
    if not isinstance(capabilities, Mapping):
        return None
    grant = capabilities.get("environments")
    return grant if isinstance(grant, Mapping) else None


async def _capabilities(broker) -> Mapping[str, Any] | None:
    """The phase's env grant (``env_grant``), asked once per broker client."""
    key = id(broker)
    if key not in _CAPABILITIES:
        _CAPABILITIES[key] = env_grant(await broker.call("capabilities"))
    return _CAPABILITIES[key]


# The sandbox, without Harbor.


class BrokerSandboxLike(Protocol):
    async def destroy(self) -> None:
        """End the sandbox at the broker; idempotent."""



@dataclass
class ExecOutput:
    stdout: str
    stderr: str
    return_code: int


class BrokerSandbox:
    """One broker env with one service and everything the module docstring
    lists. ``image`` is the pinned reference, ``network`` the broker's
    (``none`` or ``public``), ``role`` ``agent`` or ``verifier``."""

    def __init__(self, broker, settings: EnvSettings, *, image: str, network: str, role: str = "agent",
                 workdir: str | None = None, label: str = "", handles: Handles | None = None,
                 relay_launcher: Callable | None = None, sleep=None, clock: Callable[[], float] = time.monotonic,
                 pi_layer: Path | None | str = "auto", sandbox_python: Path | None | str = "auto",
                 start_budget_sec: float | None = None) -> None:
        if network not in ("none", "public"):
            raise NetworkRefused(f"broker network must be none or public, got {network!r}")
        if role not in ROLES:
            raise ValueError(f"role must be one of {ROLES}")
        self.broker = broker
        self.settings = settings
        self.image = pinned_image(image)
        self.network = network
        self.role = role
        self.workdir = workdir
        self.label = label or image
        self.handles = handles or HANDLES
        self.relay_launcher = relay_launcher or modelrelay.launch
        self._sleep = sleep or asyncio.sleep
        self._clock = clock
        self._pi_layer = pi_layer
        self._sandbox_python = sandbox_python
        # The settings' budget wins over the caller's (Harbor's build timeout).
        self.start_budget_sec = settings.start_budget_sec if settings.start_budget_sec is not None \
            else start_budget_sec
        self._deadline: float | None = None
        self._pending_create: asyncio.Future | None = None
        self.env_id: str | None = None
        self.handle: str | None = None
        self.image_view: dict = {}
        self.facts: dict = {}
        self.base_env: dict[str, str] = {}
        self.cpu_env: dict[str, str] = {}
        self.shell = "/bin/sh"
        self.cwd = "/"
        self.cpus: int | None = None
        self.cpus_source: str | None = None
        self.python: str | None = None
        self.relay = None
        self._relay_task: asyncio.Task | None = None
        self._holds_handle = False
        self.started = False
        self.stopped = False
        self.leftover: str | None = None
        self.events: list[dict] = []
        self.counters = {"execs": 0, "staged": 0, "timeouts": 0, "truncated": 0, "capacity_waits": 0,
                         "quota_waits": 0, "kills": 0}

    # Records.

    def event(self, kind: str, **detail) -> None:
        record = {"t": round(time.time(), 3), "kind": kind, "label": self.label, "env_id": self.env_id,
                  "role": self.role, **detail}
        self.events.append(record)
        LOG.debug("d153 env %s: %s", kind, detail)
        if self.settings.records:
            try:
                with open(self.settings.records, "a", encoding="utf-8") as stream:
                    stream.write(json.dumps(record, sort_keys=True, default=str) + "\n")
            except OSError as error:
                LOG.warning("d153 env record %s: %s", self.settings.records, error)

    @property
    def agent_base_url(self) -> str | None:
        route = self.settings.route
        if route is None:
            return None
        return route.sandbox_base_url(self.settings.relay_port, self.settings.relay_sid)

    # Start.

    async def start(self) -> None:
        if self.started or self.stopped:
            return
        started = self._clock()
        settings = self.settings
        if self.start_budget_sec is not None:
            self._deadline = started + float(self.start_budget_sec) - float(settings.start_reserve_sec)
            if started + float(settings.capacity_wait_sec) > self._deadline:
                self.event("start_budget", budget=self.start_budget_sec, reserve=settings.start_reserve_sec,
                           capacity_wait_sec=settings.capacity_wait_sec,
                           capacity_wait_reachable=round(max(0.0, self._deadline - started), 3))
        try:
            problems = grant_problems(await _capabilities(self.broker), settings, self.network)
            if problems:
                raise ShapeRefused("the d153 environment cannot use this grant: " + "; ".join(problems))
            entry = await self.handles.acquire(self.broker, self.image,
                                               quota_max_sec=self._wait_cap(settings.quota_wait_sec),
                                               on_event=self.event, linger_sec=settings.handle_linger_sec)
            self._holds_handle = True
            self.handle, self.image_view = entry.handle, dict(entry.view)
            await self._create()
            self.started = True
            await self._probe()
            if self.network == "public" and self.settings.blocked_hosts:
                await self._block_hosts()
            if self.role == "agent":
                await self._apply_pi_layer()
                if self.settings.route is not None:
                    await self._start_relay()
            self.event("start", seconds=round(self._clock() - started, 3), cpus=self.cpus, cpus_source=self.cpus_source,
                       cwd=self.cwd, shell=self.shell, network=self.network)
        except BaseException:
            await finish(self.destroy())
            raise

    def _wait_cap(self, limit: float) -> float:
        """``limit`` seconds, or less when the start budget ends sooner."""
        if self._deadline is None:
            return float(limit)
        return max(0.0, min(float(limit), self._deadline - self._clock()))

    def _spec(self) -> dict:
        settings = self.settings
        limits = (_CAPABILITIES.get(id(self.broker)) or {}).get("limits") or {}
        lifetime = float(settings.lifetime_sec)
        if limits.get("max_env_lifetime_sec"):
            lifetime = min(lifetime, float(limits["max_env_lifetime_sec"]))
        shape = settings.shape
        service = {"image": self.handle, "command": list(KEEPALIVE), "user": "root", "cpus": shape.cpus,
                   "memory_mb": shape.memory_mb}
        if self.workdir:
            service["working_dir"] = self.workdir  # the broker makes it, as the Engine does a WORKDIR
        return {"version": 1, "network": self.network, "lifetime_sec": lifetime, "disk_mb": shape.disk_mb,
                "services": {SERVICE: service}}

    async def _create(self) -> None:
        settings = self.settings
        broker_error = modelrelay.import_d153nel("broker").BrokerError
        last = None
        for attempt in range(1, settings.start_attempts + 1):
            await self._create_once(broker_error)
            await self.broker.call("env_start", self.env_id, 600, wait_quota=True,
                                   quota_max_sec=self._wait_cap(settings.quota_wait_sec))
            status = await self.broker.call("wait_env", self.env_id, max(1, int(self._wait_cap(900))))
            if (status or {}).get("state") == "ready":
                self.event("ready", attempt=attempt)
                return
            last = status
            self.event("not_ready", attempt=attempt, status=json.dumps(status, default=str)[:500])
            await self._destroy_env()
            if self._deadline is not None and self._clock() >= self._deadline:
                break
        raise D153EnvError(f"{self.label}: env not ready after {attempt} attempts: {last}")

    async def _create_once(self, broker_error) -> None:
        """One sandbox made (``self.env_id``), waiting out capacity refusals
        and the grant's live limits (see the module docstring)."""
        settings = self.settings
        spec = self._spec()
        first, longest = (float(v) for v in settings.capacity_retry)
        backoff = {"capacity": [first, None, longest, float(settings.capacity_wait_sec)],
                   "quota": [QUOTA_RETRY[0], None, QUOTA_RETRY[1], float(settings.quota_wait_sec)]}
        while True:
            try:
                await self._guarded_create(spec)
                return
            except broker_error as error:
                kind = is_capacity_refusal(error)
                live = getattr(error, "code", None) == "quota" and getattr(error, "field", None) in LIVE_QUOTAS
                if kind is None and not live:
                    raise
                state = backoff["capacity" if kind else "quota"]
                wait, deadline, cap, limit = state
                now = self._clock()
                if deadline is None:
                    deadline = state[1] = now + limit
                cut = self._deadline is not None and self._deadline < deadline
                if now + wait > (self._deadline if cut else deadline):
                    span = (f"the start budget ({float(self.start_budget_sec):.0f} s, the environment build timeout, "
                            f"less {float(settings.start_reserve_sec):.0f} s for the rest of the start)") if cut \
                        else f"{limit:.0f} s"
                    if kind:
                        raise CapacityTimeout(f"{self.label}: the sandbox provider had no capacity for {span} "
                                              f"({kind}): {error}") from None
                    raise CapacityTimeout(f"{self.label}: the grant's live limit {error.field} left no room for "
                                          f"{span}: {error}") from None
                if kind:
                    self.counters["capacity_waits"] += 1
                    self.event("capacity_wait", refusal=kind, wait=wait)
                else:
                    self.counters["quota_waits"] += 1
                    self.event("quota_wait", field=error.field, wait=wait)
                await self._sleep(wait)
                state[0] = min(cap, wait * 2)

    async def _guarded_create(self, spec: dict) -> None:
        """One ``env_create`` (the broker replays a busy or unknown outcome
        under its one request id). It runs in its own task: a caller cancelled
        meanwhile leaves it to ``destroy``, which waits for its answer and
        destroys the sandbox it made."""
        task = spawn(self.broker.call("env_create", spec, request_id=uuid.uuid4().hex))
        self._pending_create = task
        try:
            created = await asyncio.shield(task)
        except asyncio.CancelledError:
            raise
        except BaseException:
            self._pending_create = None
            raise
        self._pending_create = None
        self.env_id = created["env_id"]

    async def _raw(self, argv: list[str], *, timeout: float = 120, env: Mapping[str, str] | None = None,
                   cwd: str = "/"):
        return await self.broker.run(self.env_id, list(argv), service=SERVICE, cwd=cwd, user="root",
                                     env=dict(env or {}), timeout_sec=timeout)

    async def _probe(self) -> None:
        outcome = await self._raw(["/bin/sh", "-c", PROBE_SCRIPT], timeout=120)
        if outcome.state != "exited" or outcome.exit_code != 0:
            raise D153EnvError(f"{self.label}: the sandbox probe failed (state {outcome.state}, rc "
                               f"{outcome.exit_code}): {outcome.stderr[-500:]!r}")
        self.facts, env = parse_probe(outcome.stdout)
        for key in SHELL_SET_VARS:
            env.pop(key, None)
        pinned = {} if self.settings.image_env is None else dict(
            item.split("=", 1) for item in self.settings.image_env)
        dropped = sorted(k for k in env if (k in ACCOUNT_VARS or k.startswith(DAEMON_PREFIXES)) and k not in pinned)
        for key in dropped:
            env.pop(key)
        mismatched = sorted(k for k, v in pinned.items() if env.get(k) != v)
        env.update(pinned)
        self.base_env = env
        self.shell = self.facts.get("bash") or "/bin/sh"
        self.cwd = (self.workdir or self.settings.image_workdir
                    or (self.image_view.get("workdir") or "").rstrip("/") or "/")
        self.cpus, self.cpus_source = cpu_count(self.facts, self.settings.shape.cpus)
        self.cpu_env = cpu_environment(self.cpus) if self.settings.cpu_env else {}
        self.event("probe", cpus=self.cpus, cpus_source=self.cpus_source, nproc=self.facts.get("nproc"),
                   cgroup=cgroup_cpus(self.facts), env_keys=len(env), image_env_mismatch=mismatched, dropped=dropped,
                   env_count=self.image_view.get("env_count"), glibc=self.facts.get("glibc"),
                   musl=bool(self.facts.get("musl")))

    async def _block_hosts(self) -> None:
        outcome = await self._raw(["/bin/sh", "-c", hosts_block_command(tuple(self.settings.blocked_hosts))],
                                  timeout=60)
        self.event("hosts_blocked", hosts=len(self.settings.blocked_hosts), rc=outcome.exit_code)

    # Pi layer and relay.

    def _pi_archive(self) -> tuple[Path, dict] | None:
        option = self._pi_layer if self._pi_layer != "auto" else self.settings.pi_layer
        if option in (None, "", "off"):
            return None
        path = PI_LAYER_ARCHIVE if option == "auto" else Path(option)
        if not path.is_file():
            if option == "auto":
                return None
            raise D153EnvError(f"the Pi layer {path} is missing")
        record_path = path.with_name("pi-layer.json")
        try:
            record = json.loads(record_path.read_text())
        except (OSError, ValueError) as error:
            raise D153EnvError(f"the Pi layer record {record_path}: {error}") from None
        if record.get("archive") != path.name or not record.get("sha256"):
            raise D153EnvError(f"the Pi layer record {record_path} does not describe {path.name}")
        CHECKED.check(path, record["sha256"], "the Pi layer")
        return path, record

    async def _apply_pi_layer(self) -> None:
        found = self._pi_archive()
        if found is None:
            return
        path, record = found
        problem = libc_problem(self.facts)
        if problem:
            raise LayerRefused(f"{self.label}: the Pi layer's Node.js {record.get('node')} needs glibc "
                               f"{PI_NODE_GLIBC[0]}.{PI_NODE_GLIBC[1]} or later and {problem}; this image cannot "
                               "run the pinned Pi offline (its installer would need the network, which this "
                               "sandbox does not have)")
        if not self.facts.get("tar"):
            raise LayerRefused(f"{self.label}: the image has no tar, so the Pi layer cannot be unpacked")
        started = self._clock()
        if self.facts.get("gzip"):
            remote = f"{STAGE_DIR}/{path.name}"
            await self.broker.put_path(self.env_id, path, remote, file_mode=0o644)
            done = await self._raw(["/bin/sh", "-c", f"tar -xzf {shlex.quote(remote)} -C / --no-same-owner; "
                                    f"rc=$?; rm -f {shlex.quote(remote)}; exit $rc"], timeout=600)
            if done.state != "exited" or done.exit_code != 0:
                raise D153EnvError(f"{self.label}: unpacking the Pi layer failed (rc {done.exit_code}): "
                                   f"{done.stderr[-500:]!r}")
        else:
            plain = await asyncio.to_thread(_plain_layer, path, record["sha256"])
            with open(plain, "rb") as stream:
                await self.broker.put_tar(self.env_id, "/", stream)
        root = str(record.get("root") or "/opt/node").rstrip("/")
        check = await self._raw(["/bin/sh", "-c", f"PATH={shlex.quote(root)}/bin:$PATH; node --version && "
                                 "pi --version"], timeout=120, env=self.base_env)
        lines = [line.strip() for line in check.stdout.decode("utf-8", "replace").splitlines() if line.strip()]
        want = (str(record.get("node")), str(record.get("pi")))
        if check.exit_code != 0 or len(lines) < 2 or (lines[0], lines[-1]) != want:
            raise LayerRefused(f"{self.label}: the Pi layer does not run in this image (node and pi report "
                               f"{lines[:1] + lines[-1:]}, want {list(want)}, rc {check.exit_code}): "
                               f"{check.stderr.decode('utf-8', 'replace')[-300:]!r}")
        self.event("pi_layer", seconds=round(self._clock() - started, 3), node=lines[0], pi=lines[-1])

    def _python_archive(self) -> tuple[Path, str]:
        option = self._sandbox_python if self._sandbox_python != "auto" else self.settings.sandbox_python
        if option in (None, "", "off"):
            raise D153EnvError(f"{self.label}: the image has no {PY311} for relayd and no bundled CPython is set")
        pin_path = None
        for candidate in (modelrelay.tools_dir() / "bootstrap.json", modelrelay.tools_dir().parent / "bootstrap.json"):
            if candidate.is_file():
                pin_path = candidate
                break
        pin = (json.loads(pin_path.read_text()) if pin_path else {}).get("sandbox_python") or {}
        if not pin.get("sha256"):
            raise D153EnvError("bootstrap.json has no sandbox_python pin for the relay's CPython 3.11")
        path = Path(os.environ.get(SANDBOX_PYTHON_ENV) or pin["path"]) if option == "auto" else Path(option)
        if not path.is_file():
            raise D153EnvError(f"the bundled CPython 3.11 {path} is missing (set {SANDBOX_PYTHON_ENV})")
        CHECKED.check(path, pin["sha256"], "the bundled CPython 3.11")
        return path, pin["sha256"]

    async def _relay_python(self) -> str:
        if self.facts.get("py311"):
            return PY311
        path, _ = self._python_archive()
        if not (self.facts.get("tar") and self.facts.get("gzip")):
            raise D153EnvError(f"{self.label}: the image has no {PY311} and no tar and gzip to unpack the "
                               "bundled CPython 3.11 for relayd")
        remote = f"{STAGE_DIR}/python311.tar.gz"
        await self.broker.put_path(self.env_id, path, remote, file_mode=0o644)
        done = await self._raw(["/bin/sh", "-c", f"mkdir -p {PYTHON_DIR} && tar -xzf {remote} -C {PYTHON_DIR} "
                                f"--strip-components=1 --no-same-owner; rc=$?; rm -f {remote}; exit $rc"], timeout=600)
        if done.state != "exited" or done.exit_code != 0:
            raise D153EnvError(f"{self.label}: unpacking the bundled CPython 3.11 failed (rc {done.exit_code}): "
                               f"{done.stderr[-500:]!r}")
        check = await self._raw([BUNDLED_PYTHON, "-I", "-S", "-c", "import sys; print('%d.%d' % sys.version_info[:2])"],
                                timeout=60)
        if check.exit_code != 0 or check.stdout.decode(errors="replace").strip() != "3.11":
            raise D153EnvError(f"{self.label}: the bundled CPython 3.11 does not run in this image "
                               f"(rc {check.exit_code})")
        return BUNDLED_PYTHON

    async def _start_relay(self) -> None:
        settings = self.settings
        route = settings.route
        self.python = await self._relay_python()

        def on_fault(record: dict) -> None:
            self.event("relay_fault", fault=json.dumps(record, default=str)[:500])

        self.relay = await self.relay_launcher(
            self.broker, self.env_id, route, port=settings.relay_port, sid=settings.relay_sid,
            python=self.python, relayd=RELAYD, run_dir=RUN_DIR, on_fault=on_fault)
        self._relay_task = asyncio.ensure_future(self._supervise_relay(self.relay))
        try:
            hello = await self.relay.wait_ready(settings.relay_ready_sec)
        except asyncio.TimeoutError:
            raise D153EnvError(f"{self.label}: relayd sent no HELLO within {settings.relay_ready_sec} s") from None
        self.event("relay", port=settings.relay_port, base_url=self.agent_base_url, hello=hello)

    async def _supervise_relay(self, channel) -> None:
        """Run the channel for the sandbox's life; a channel whose relayd ended
        while it is still open is restarted on the same port."""
        while not self.stopped:
            try:
                await channel.run()
            except asyncio.CancelledError:
                raise
            except Exception as error:  # noqa: BLE001
                self.event("relay_error", error=f"{type(error).__name__}: {error}"[:300])
            if self.stopped or getattr(channel, "closed", False):
                return
            try:
                await channel.restart()
            except asyncio.CancelledError:
                raise
            except Exception as error:  # noqa: BLE001
                self.event("relay_restart_error", error=f"{type(error).__name__}: {error}"[:300])
            await self._sleep(1.0)

    async def _stop_relay(self) -> dict | None:
        channel, task = self.relay, self._relay_task
        self.relay, self._relay_task = None, None
        stats = None
        if channel is not None:
            try:
                stats = await asyncio.wait_for(channel.close(), timeout=30)
            except Exception as error:  # noqa: BLE001 (the env is destroyed next anyway)
                self.event("relay_close_error", error=f"{type(error).__name__}: {error}"[:300])
        if task is not None:
            task.cancel()
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=10)
            except BaseException as error:  # noqa: BLE001 (cancelled or failed)
                if isinstance(error, (KeyboardInterrupt, SystemExit)):
                    raise
        return stats if isinstance(stats, Mapping) else None

    # Exec.

    def exec_environment(self, env: Mapping[str, str] | None = None) -> dict[str, str]:
        """The CPU variables, then the image's environment, then Harbor's
        (task, persistent, the exec's): a later one wins."""
        merged = {**self.cpu_env, **self.base_env}
        merged.update({str(k): str(v) for k, v in (env or {}).items()})
        return merged

    async def exec(self, command: str, *, cwd: str | None = None, env: Mapping[str, str] | None = None,
                   timeout_sec: float | None = None, user: str | int | None = None) -> ExecOutput:
        if not self.started or self.stopped or self.env_id is None:
            raise D153EnvError("the d153 sandbox is not running")
        broker_error = modelrelay.import_d153nel("broker").BrokerError
        if not command:
            raise ValueError("empty command")
        self.counters["execs"] += 1
        exec_env = self.exec_environment(env)
        argv = [self.shell, "-c", command]
        if (argv_bytes(argv, exec_env) > COMMAND_CAP or control_bytes(argv, exec_env) > CONTROL_LIMIT
                or not _strict_utf8(command)):
            self.counters["staged"] += 1
            path = f"{RUN_DIR}/cmd-{self.counters['staged']}-{uuid.uuid4().hex[:8]}.sh"
            try:
                await self.broker.put_file(self.env_id, path, command.encode("utf-8", "surrogateescape"), mode=0o600)
            except broker_error as error:
                raise ExecLost(f"staging a long command failed: {error}") from error
            argv = ["/bin/sh", "-c", STAGED_WRAPPER, "sh", path, self.shell]
            if argv_bytes(argv, exec_env) > COMMAND_CAP or control_bytes(argv, exec_env) > CONTROL_LIMIT:
                raise D153EnvError("the exec environment alone exceeds the broker's request limits")
        seconds = None if timeout_sec is None else max(1, int(math.ceil(float(timeout_sec))))
        # The broker takes a user name or a decimal uid as a string (Harbor allows an int).
        user_name = None if user is None else str(user)
        start = spawn(self.broker.start_exec(self.env_id, argv, service=SERVICE, cwd=cwd or self.cwd,
                                             env=exec_env, user=user_name, timeout_sec=seconds))
        try:
            exec_id = await asyncio.shield(start)
        except asyncio.CancelledError:
            await finish(self._kill_started(start))
            raise
        except broker_error as error:
            raise self._exec_error(error) from error
        try:
            outcome = await self.broker.follow(exec_id, timeout_sec=seconds)
        except asyncio.CancelledError:
            # Harbor's agent timeout or a cancelled trial: the command must not
            # outlive it (a shared verifier runs next in this sandbox).
            await finish(self._kill(exec_id))
            raise
        except broker_error as error:
            raise ExecLost(f"exec failed: {error}") from error
        if outcome.truncated:
            self.counters["truncated"] += 1
            self.event("output_truncated", stdout=len(outcome.stdout), stderr=len(outcome.stderr))
        if outcome.state == "timed_out" or (outcome.state == "killed" and outcome.killed_by_client):
            self.counters["timeouts"] += 1
            raise RuntimeError(f"Command timed out after {seconds} seconds")
        if outcome.state == "exited" or (outcome.state == "killed" and outcome.reason == "interrupt"):
            code = outcome.exit_code
            return ExecOutput(outcome.stdout.decode("utf-8", "replace"), outcome.stderr.decode("utf-8", "replace"),
                              -1 if code is None else int(code))
        raise ExecLost(f"exec ended as {outcome.state} ({outcome.reason}); the sandbox is gone")

    @staticmethod
    def _exec_error(error: BaseException) -> Exception:
        """A refused exec start: a bad argument (``invalid`` on a field of the
        request) is a ValueError naming it; anything else, a lost sandbox."""
        if getattr(error, "code", None) == "invalid" and getattr(error, "field", None) not in _GONE_FIELDS:
            return ValueError(f"the broker refused the exec request ({error.field}): {error}")
        return ExecLost(f"exec failed: {error}")

    async def _kill_started(self, start: asyncio.Future) -> None:
        try:
            exec_id = await asyncio.shield(start)
        except asyncio.CancelledError:
            if not start.done():
                raise
            return
        except Exception:  # noqa: BLE001 (refused: no exec was started)
            return
        await self._kill(exec_id)

    async def _kill(self, exec_id: str) -> None:
        """Kill a cancelled exec's process group (best effort: a sandbox
        already gone has nothing left to kill)."""
        self.counters["kills"] += 1
        try:
            await self.broker.call("exec_kill", exec_id, "KILL", "group")
            self.event("exec_killed", exec_id=exec_id)
        except Exception as error:  # noqa: BLE001
            self.event("exec_kill_error", exec_id=exec_id, error=f"{type(error).__name__}: {error}"[:300])

    # Files.

    async def upload_file(self, source: Path | str, target: str) -> None:
        self._require_running()
        await self.broker.put_path(self.env_id, Path(source), str(target), file_mode=None)

    async def upload_dir(self, source: Path | str, target: str) -> None:
        self._require_running()
        if not PurePosixPath(str(target)).name:
            raise ValueError(f"cannot upload a directory onto {target!r}")
        await self.broker.put_path(self.env_id, Path(source), str(target), file_mode=None)

    async def download_file(self, source: str, target: Path | str) -> None:
        self._require_running()
        broker_error = modelrelay.import_d153nel("broker").BrokerError
        path = str(source)
        for _ in range(2):
            with tempfile.TemporaryFile() as spool:
                try:
                    await self.broker.fetch_tar(self.env_id, path, spool)
                except broker_error as error:
                    if error.code == "invalid":
                        raise FileNotFoundError(source) from error
                    raise ExecLost(f"download of {source} failed: {error}") from error
                spool.seek(0)
                with tarfile.open(fileobj=spool, mode="r:") as archive:
                    members = [m for m in archive.getmembers() if m.name not in (".", "./")]
                    if len(members) != 1:
                        raise IsADirectoryError(f"{source} is not a single file")
                    member = members[0]
                    if member.issym():
                        resolved = await self._raw(["readlink", "-f", path], timeout=30)
                        path = resolved.stdout.decode(errors="replace").strip()
                        if resolved.exit_code != 0 or not path:
                            raise FileNotFoundError(source)
                        continue
                    if not member.isfile():
                        raise IsADirectoryError(f"{source} is not a regular file")
                    dest = Path(target)
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    extracted = archive.extractfile(member)
                    with open(dest, "wb") as out:
                        for chunk in iter(lambda: extracted.read(1 << 20), b""):
                            out.write(chunk)
                    return
        raise FileNotFoundError(source)

    async def download_dir(self, source: str, target: Path | str) -> None:
        self._require_running()
        broker_error = modelrelay.import_d153nel("broker").BrokerError
        dest = Path(target)
        dest.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryFile() as spool:
            try:
                await self.broker.fetch_tar(self.env_id, str(source).rstrip("/") or "/", spool)
            except broker_error as error:
                if error.code == "invalid":
                    raise FileNotFoundError(source) from error
                raise ExecLost(f"download of {source} failed: {error}") from error
            spool.seek(0)
            with tarfile.open(fileobj=spool, mode="r:") as archive:
                extract_below(archive, dest)

    def _require_running(self) -> None:
        if not self.started or self.stopped or self.env_id is None:
            raise D153EnvError("the d153 sandbox is not running")

    # Stop.

    async def _destroy_env(self) -> None:
        broker_error = modelrelay.import_d153nel("broker").BrokerError
        pending, self._pending_create = self._pending_create, None
        if pending is not None:
            # A create its caller stopped waiting for: whatever it made is destroyed.
            try:
                created = await asyncio.shield(pending)
            except asyncio.CancelledError:
                if not pending.done():   # this destroy was cancelled: the next one reaps it
                    self._pending_create = pending
                    raise
            except Exception as error:  # noqa: BLE001 (refused: nothing was made)
                if getattr(error, "code", None) == "unknown-outcome":
                    self.event("leftover", leftover=None, error=f"create outcome unknown: {error}"[:300])
                    LOG.error("d153 env create of %s ended with an unknown outcome: %s", self.label, error)
            else:
                self.env_id = self.env_id or created["env_id"]
                self.event("create_reaped", created=created["env_id"])
        if self.env_id is None:
            return
        env_id, self.env_id = self.env_id, None
        try:
            await self.broker.call("env_destroy", env_id)
            self.event("destroyed", destroyed=env_id)
        except broker_error as error:
            if error.code in ("invalid", "not-found") or _GONE.search(str(error)):
                self.event("destroyed", destroyed=env_id, already_gone=True)
                return
            self.leftover = env_id
            self.event("leftover", leftover=env_id, error=str(error)[:300])
            LOG.error("d153 env %s was not destroyed: %s", env_id, error)

    async def destroy(self) -> None:
        """End the sandbox whatever state it is in; idempotent (callers run it
        shielded, so a cancelled caller does not stop it half way)."""
        if self.stopped and self._pending_create is None and self.env_id is None:
            return
        if self.stopped:   # an earlier destroy was cancelled before it ended the sandbox
            await self._destroy_env()
            return
        self.stopped = True
        relay = await self._stop_relay()
        try:
            await self._destroy_env()
        finally:
            if self._holds_handle:
                self._holds_handle = False
                await self.handles.release(self.broker, self.image, self.settings.handle_linger_sec)
            self.event("stop", relay=relay, **self.counters)


def extract_below(archive: tarfile.TarFile, dest: Path) -> None:
    """Extract a ``copy_out`` tar (``./<name>/...``) with its top directory
    stripped, refusing members that leave ``dest``."""
    root = dest.resolve()
    for member in archive.getmembers():
        parts = [p for p in PurePosixPath(member.name).parts if p not in (".", "")]
        if len(parts) <= 1:
            continue
        rel = PurePosixPath(*parts[1:])
        if rel.is_absolute() or ".." in rel.parts:
            raise ValueError(f"unsafe archive member {member.name!r}")
        member = member.replace(name=str(rel)) if hasattr(member, "replace") else member
        if not hasattr(tarfile, "data_filter"):  # pragma: no cover (Python before 3.12)
            member.name = str(rel)
            archive.extract(member, root)
            continue
        archive.extract(member, root, filter="data")


_PLAIN: dict = {}


def _plain_layer(path: Path, sha256: str) -> Path:
    """An uncompressed copy of a gzip layer (for an image without gzip), once per process."""
    key = (str(path), sha256)
    cached = _PLAIN.get(key)
    if cached is not None and Path(cached).is_file():
        return Path(cached)
    import gzip

    handle, name = tempfile.mkstemp(prefix="d153-layer-", suffix=".tar")
    with os.fdopen(handle, "wb") as out, gzip.open(path, "rb") as source:
        for chunk in iter(lambda: source.read(1 << 20), b""):
            out.write(chunk)
    _PLAIN[key] = name
    return Path(name)


class BrokerLifecycle:
    """The sandbox lifecycle of one trial environment, without Harbor.

    ``stop(delete)`` always destroys the sandbox and forgets it: Harbor's
    single step trial stops the agent's environment before a separate
    verifier starts (``trial/single_step.py``), and Work's live cap counts
    every sandbox the broker still holds, so a sandbox kept for a later
    ``delete`` would double a trial's footprint."""

    def __init__(self) -> None:
        self.sandbox: BrokerSandboxLike | None = None
        self.stops: list[bool] = []

    def attach(self, sandbox: BrokerSandboxLike) -> None:
        if self.sandbox is not None:
            raise RuntimeError("this environment already holds a broker sandbox")
        self.sandbox = sandbox

    async def stop(self, delete: bool) -> None:
        self.stops.append(bool(delete))
        sandbox, self.sandbox = self.sandbox, None
        if sandbox is not None:
            await sandbox.destroy()


def role_of(session_id: str | None) -> str:
    """Harbor 0.23 names a separate verifier's environment ``<trial>__verifier...``."""
    return "verifier" if "__verifier" in str(session_id or "") else "agent"


def network_for(settings: EnvSettings, modes: list[str]) -> tuple[str, str | None]:
    """The broker network for Harbor's policy modes (``no-network``,
    ``public``, ``allowlist``; the first is the start policy), and a note
    when Work's ``none`` replaces what the task declared."""
    if settings.network == "none":
        declared = sorted(set(modes) - {"no-network"})
        return "none", (f"the task declares {declared}; Work's sandboxes run with network none" if declared else None)
    if len(set(modes)) > 1:
        raise NetworkRefused(f"the task's phases need network modes {sorted(set(modes))}; a d153 sandbox keeps "
                             "one network for its life")
    mode = modes[0] if modes else "public"
    if mode == "allowlist":
        raise NetworkRefused("network allowlists are not supported by the d153 environment (network task mode)")
    return ("none" if mode == "no-network" else "public"), None


def pi_base_url(settings: EnvSettings | None = None) -> str:
    """The base URL an agent in a d153 sandbox uses for the model (the
    settings of ``D153_HARBOR_ENV`` when none are given)."""
    settings = settings or EnvSettings.load()
    route = settings.route
    if route is None:
        raise ValueError("no model_url is set for the d153 environment")
    return route.sandbox_base_url(settings.relay_port, settings.relay_sid)


def _build_class() -> type:
    from harbor.environments.base import BaseEnvironment, ExecResult  # noqa: PLC0415 (Harbor only where used)
    from harbor.environments.capabilities import (  # noqa: PLC0415
        EnvironmentCapabilities,
        EnvironmentResourceCapabilities,
    )

    class D153BrokerEnvironment(BaseEnvironment):
        """Harbor environment over the RSI-Harness broker (see the module docstring)."""

        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self._d153 = BrokerLifecycle()
            self._d153_settings = EnvSettings.load(spec=kwargs.pop("d153", None),
                                                   path=kwargs.pop("d153_config", None),
                                                   lifetime=kwargs.pop(LIFETIME_KWARG, None))
            self._d153_network = "none"
            self._d153_notes: list[str] = []
            self._d153_sandbox: BrokerSandbox | None = None
            super().__init__(*args, **kwargs)

        @staticmethod
        def type() -> str:
            return ENVIRONMENT_TYPE

        @property
        def capabilities(self) -> EnvironmentCapabilities:
            none_mode = self._d153_settings.network == "none"
            # In Work's mode every policy is enforced as network none, stricter than
            # any allowlist, and a change between phases keeps none.
            return EnvironmentCapabilities(
                disable_internet=True,
                network_allowlist=none_mode,
                network_allowlist_hostnames=none_mode,
                network_allowlist_wildcard_hostnames=none_mode,
                network_allowlist_ipv4_addresses=none_mode,
                network_allowlist_ipv6_addresses=none_mode,
                network_allowlist_ipv4_cidrs=none_mode,
                network_allowlist_ipv6_cidrs=none_mode,
                dynamic_network_policy=none_mode,
            )

        @classmethod
        def resource_capabilities(cls) -> EnvironmentResourceCapabilities:
            return EnvironmentResourceCapabilities(cpu_request=True, memory_request=True)

        def _policy_modes(self) -> list[str]:
            policies = [self._network_policy, *getattr(self, "_phase_network_policies", [])]
            return [str(getattr(p.network_mode, "value", p.network_mode)) for p in policies]

        def _validate_definition(self) -> None:
            cfg = self.task_env_config
            pinned_image(getattr(cfg, "docker_image", None))
            _, clamped = check_shape((cfg.cpus, cfg.memory_mb, cfg.storage_mb), self._d153_settings)
            self._d153_network, note = network_for(self._d153_settings, self._policy_modes())
            self._d153_notes = [n for n in ([note] if note else []) + [f"clamped {c}" for c in clamped]]

        async def _apply_network_policy(self, network_policy) -> None:
            # Work's mode only (dynamic_network_policy): the sandbox keeps network none.
            self._d153_notes.append(f"phase policy {getattr(network_policy.network_mode, 'value', '?')} kept "
                                    "as network none")

        async def start(self, force_build: bool) -> None:
            if self._d153.sandbox is not None:
                raise RuntimeError("this environment already holds a broker sandbox")
            settings = self._d153_settings
            # Harbor cancels start after the task's build timeout (times a multiplier this class does not see).
            budget = getattr(self.task_env_config, "build_timeout_sec", None)
            sandbox = BrokerSandbox(shared_broker(settings.broker_threads), settings,
                                    image=self.task_env_config.docker_image, network=self._d153_network,
                                    role=role_of(self.session_id), workdir=self.task_env_config.workdir,
                                    label=self.session_id, start_budget_sec=budget)
            for note in self._d153_notes:
                sandbox.event("note", note=note)
            self._d153_sandbox = sandbox
            self._d153.attach(sandbox)
            try:
                await sandbox.start()
                await self.ensure_dirs(self._mount_targets(writable_only=True))
                await self._upload_environment_dir_after_start()
            except BaseException:
                await finish(self._d153.stop(True))
                raise

        async def stop(self, delete: bool) -> None:
            await finish(self._d153.stop(delete))

        def _sandbox(self) -> BrokerSandbox:
            sandbox = self._d153.sandbox
            if sandbox is None:
                raise RuntimeError("the d153 environment is not started")
            return sandbox

        @property
        def model_base_url(self) -> str | None:
            """The base URL of the model relay inside this sandbox, or None."""
            return None if self._d153_sandbox is None else self._d153_sandbox.agent_base_url

        async def exec(self, command, cwd=None, env=None, timeout_sec=None, user=None) -> ExecResult:
            out = await self._sandbox().exec(command, cwd=cwd, env=self._merge_env(env), timeout_sec=timeout_sec,
                                             user=self._resolve_user(user))
            return ExecResult(stdout=out.stdout, stderr=out.stderr, return_code=out.return_code)

        async def upload_file(self, source_path, target_path):
            await self._sandbox().upload_file(source_path, str(target_path))

        async def upload_dir(self, source_dir, target_dir):
            await self._sandbox().upload_dir(source_dir, str(target_dir))

        async def download_file(self, source_path, target_path):
            await self._sandbox().download_file(str(source_path), target_path)

        async def download_dir(self, source_dir, target_dir):
            await self._sandbox().download_dir(str(source_dir), target_dir)

    D153BrokerEnvironment.__module__ = __name__
    D153BrokerEnvironment.__qualname__ = "D153BrokerEnvironment"
    return D153BrokerEnvironment


_CLASS: type | None = None


def __getattr__(name: str):
    global _CLASS
    if name == "D153BrokerEnvironment":
        if _CLASS is None:
            _CLASS = _build_class()
        return _CLASS
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
