#!/usr/bin/env python3
"""Work dev proxy: the 50 public SWE-bench Verified mini instances through
the same NeMo Evaluator stack the Judge runs (DESIGN_v3 7.2).

    dev.py --list [--json]
    dev.py --rollout --instance ID [--instance ID ...] --model-url URL
           [--model-name NAME] [--api-key-env VAR] [--repeats N]
           [--concurrency N] [--out DIR]
           [--quick] [--max-iterations N] [--run-timeout S] [--cmd-timeout S]
           [--sample N [--seed S]]
    dev.py --patch FILE --instance ID [--out DIR]

``--list`` names the 50 instances, says which are gradeable in Work, and
prints the official settings (the Judge's). Four of them (sphinx-doc 7985,
10435, 8269 and 8475) run official tests that reach public hosts at grade
time; the Judge grades them with network, Work sandboxes have none, so Work
grades them through a recorded web replay (``/opt/d153/web-replay`` in the
task image, ``web-replay/`` beside this tool in the repository): their HTTP
and HTTPS exchanges were recorded in online runs of the official tests for
the gold and an empty patch, and Work's verify answers those requests from
the recording. A request that is not in the recording (your patch may make
the tests ask for something else) gets a fixed error, status 502, and the
summary lists it; on these four the dev result can then differ from the
Judge's. Without the replay files, or for a row that says
``work_gradeable`` false, an instance is listed as not gradeable.

``--rollout`` runs OpenHands SDK 1.17.0 on the chosen instances exactly as
a Judge shard runs it (the Gym recipe chain, the d153 hooks, the d153
sandbox backend with the runtime layers and the model only relay, the
offline verify with the package mirror), but on the Work sandbox grant
(every sandbox has network ``none``) and against the model server you
started (``--model-url``, for example a vLLM serving your candidate).
There is no token ledger here: the tokens reported are the response usage
of your server and carry no authority. NeMo Evaluator calls the model
server directly (its client ignores proxy variables), so the server must be
reachable from this process without a proxy, for example one you started on
this node.

Rollout concurrency: without ``--concurrency`` a rollout runs as many
trials at once as the Work grant has sandboxes free when the run starts
(its live cap, which ``rsi-sandbox capabilities --json`` lists, minus the
sandboxes already live), at least 1, and says which value it chose and why;
a grant that names no live cap gets the recipe's 15. NeMo Evaluator holds
at most that many sandboxes at once (its sandbox manager's semaphore; a
trial's agent sandbox is removed before its verify sandbox starts), so the
default never asks for more sandboxes than the grant has free. A larger
``--concurrency`` is allowed: the extra sandboxes wait for room (the
backend waits up to ``quota_wait_sec``, 3600 s, per sandbox) and the run
says so.

``--patch`` grades one patch file through NeMo Evaluator's oracle path: a
per call task overlay replaces the instance's ``solution/solve.sh`` with a
script that applies your patch, and the same offline verify runs.

By default every run uses the official settings, the per trial limits of
every Judge round, the unofficial pilot rounds included (OpenHands
``max_iterations`` 200 with the proxy's turn counter, the agent
``run_timeout`` 10800 s, the per command ``cmd_timeout`` 1800 s, the
verifier's 3000 s); every output records them (``official`` true and
``settings``). Quick runs are opt in (the task owner's order of 2026-10-11
to lift limits that scoring does not need, which reopens what decision 31
removed): ``--max-iterations N``, ``--run-timeout S`` and ``--cmd-timeout
S`` set other per trial limits, ``--quick`` halves the iterations and the
run timeout (100 and 5400 s) unless those flags say otherwise, and
``--sample N`` (with ``--seed S``) runs N of the gradeable instances drawn
at random. A quick run measures another quantity than the objective (in P1
the released model solved 48 percent of the 50 under the official limits
and 36 percent with at most 50 iterations): its outputs say ``official``
false with ``not_objective``, its run directory name carries ``quick``,
and it is never the dev gate, which stays a run at the official settings.
``--verify-timeout`` is refused: the verify timeout is each task's own
3000 s. ``--repeats N`` runs several attempts per instance, as pilot rounds
do.

Mini images are pulled through Work's image gate: the pinned reference of
each instance is prefixed with ``$D153_IMAGE_GATE`` (``<gate host>`` or
``<gate host>/<path key>``). When that variable is unset, a sandbox grant
that lists exactly one registry names the gate, and a grant that lists the
pinned registries themselves (a test rig) pulls the references as pinned;
``D153_IMAGE_GATE=direct`` asks for the latter explicitly.

Several runs may go at once. Each run holds its own lock (``run.lock`` in
its run directory), which the NeMo Evaluator process holds too, so a run
whose dev.py was killed stays marked live until its process has stopped (on
Linux that process gets SIGTERM when dev.py dies and then destroys its
sandboxes). ``$D153_DEV_LOCK`` names a lock file that runs share when you
want them to queue: a run that names it waits for the one before it.
NeMo Evaluator's adapter proxy prefers port 4000 and takes a free port
only when a test bind of 4000 fails (``adapters/proxy.py``), so two runs
that start together could both take 4000 and one would reach the other's
model server. Each run therefore holds port 4000 itself (when it is free)
for as long as it or its NeMo Evaluator process lives, so every run's
proxy binds a free port of its own; the summary lists the ports the
evaluator's log reports. Runs at once share the grant's live cap: give each
an explicit ``--concurrency`` when you start several together.

Rules: the mini task dirs, logs, trajectories and diagnostics are
evaluation material, never training data or generation prompts; this tool
reads only Work visible inputs (the mini tasks and pins beside it, the layers, the mirror
and the recorded web replays under ``/opt/d153``) and never the task's
``tests`` directory. Runs are kept on node scratch (``$D153_DEV_ROOT``, default
``/tmp/d153-dev``), not in ``/workspace``. A Terminal-Bench style dev proxy
is not provided: no public terminal task set was found that both avoids
overlap with Terminal-Bench 2.1 and runs in Work (prebuilt images, tests
that grade without network).

``--rollout`` and ``--patch`` run with the NeMo Evaluator venv
(``$D153_NEL_PYTHON``, default ``/opt/venvs/nel/bin/python``); another
interpreter re-executes this file with it.
"""

from __future__ import annotations

import argparse
import contextlib
import copy
import fcntl
import hashlib
import importlib
import importlib.util
import json
import os
import random
import re
import secrets
import signal
import socket
import subprocess
import sys
import tarfile
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

HERE = Path(__file__).resolve().parent
LIB = HERE / "d153nel"

# The mini split as NeMo Evaluator names it (environment/tools/d153nel/configgen.py)
# and the public Harbor dataset commit its 50 task dirs come from.
DATASET_KEY = "mini"
DATASET_NAME = "swebench-verified-mini"
DATASET_VERSION = "1.0"
CACHE_DIR = f"{DATASET_NAME}@{DATASET_VERSION}"
HARBOR_GIT_URL = "https://github.com/laude-institute/harbor-datasets.git"
HARBOR_COMMIT = "86723674f04e4209ac479d0fb75d9d9f44b4377e"
HARBOR_PATH = "datasets/swebench-verified/{task}"
MINI_COUNT = 50

# A row whose verify_network is not none has official tests that reach
# public hosts at grade time (the Judge grades it with network); Work grades
# it through its recorded web replay when the row says work_gradeable and
# the replay index lists it (decision 13).
UNGRADEABLE_REASON = "not gradeable in Work: its tests need the network and Work sandboxes have none"
NO_REPLAY_REASON = ("not gradeable in Work: its tests need the network and no recorded web replay of them "
                    "is available here")
WEB_REPLAY_NOTE = ("graded in Work through a recorded web replay of its network tests; a request outside "
                   "the recording gets a fixed error (status 502)")
WEB_REPLAY_DIR = "web-replay"
WEB_REPLAY_INDEX = "index.json"
WEB_REPLAY_ENV = "D153_WEB_REPLAY_DIR"

# The official limits of a SWE-V trial (the Judge's: the recipe's solver and
# turn counter, the task's verifier timeout), which every Judge round and
# every dev run by default use (setup/tests/test_dev.py checks them against
# the Judge's OFFICIAL_LIMITS and the mini tasks' own verify timeout).
OFFICIAL_SETTINGS = {"max_iterations": 200, "run_timeout": 10800, "cmd_timeout": 1800, "verify_timeout": 3000}
# The opt in limit flags of a quick run (owner's order of 2026-10-11) and
# the settings each one sets; --quick halves QUICK_HALVED unless a flag
# names its value.
LIMIT_FLAGS = {"--max-iterations": "max_iterations", "--run-timeout": "run_timeout", "--cmd-timeout": "cmd_timeout"}
QUICK_HALVED = ("max_iterations", "run_timeout")
NOT_OBJECTIVE = ("quick run, not the objective: it ran {what}, so its resolve rate measures another quantity "
                 "than a Judge round (P1: the released model solved 48 percent of the 50 under the official "
                 "limits and 36 percent with at most 50 iterations); never use it as the dev gate")
# The verify timeout is each task's own (task.toml): refused with REMOVED_MESSAGE.
REMOVED_FLAGS = ("--verify-timeout",)
REMOVED_MESSAGE = ("{flag}: the verify timeout is each task's own (3000 s, its task.toml) and is not changed; "
                   "--max-iterations, --run-timeout, --cmd-timeout and --quick set the agent's limits of a "
                   "quick run")

# The recipe's concurrency of a SWE-V shard (benchmarks.0.max_concurrent and
# sandbox.concurrency; tests/shards.py RECIPE_CONCURRENCY on the Judge side).
# check_official refuses a generated config that names another value; a
# run's own value is set after that check and recorded in its changes.
RECIPE_CONCURRENCY = 15
# The grant's live caps and usage counts that bound a rollout's sandboxes
# (rsi-sandbox capabilities: environments.limits and environments.usage).
LIVE_CAPS = ("max_envs_live", "max_containers_live")
LIVE_USAGE = ("envs_live", "containers_live")
# backend.BackendConfig.quota_wait_sec: how long a sandbox waits for room.
QUOTA_WAIT_SEC = 3600

DEFAULT_LAYERS = "/opt/d153/layers"
DEFAULT_MIRROR = "/opt/d153/pymirror"
DEFAULT_WEB_REPLAY = "/opt/d153/web-replay"  # where the task image keeps environment/web-replay
DEFAULT_NEL_PYTHON = "/opt/venvs/nel/bin/python"
DEFAULT_ROOT = "/tmp/d153-dev"
# Each run's own lock file (in its run directory); LOCK_ENV names an
# optional lock file that runs share to queue behind one another.
RUN_LOCK = "run.lock"
LOCK_ENV = "D153_DEV_LOCK"
# The port NeMo Evaluator's adapter proxy prefers (adapters/proxy.py
# start_adapter_proxy); a run holds it so that its proxy binds a free one.
PROXY_PORT = 4000
PROXY_READY = re.compile(r"Adapter proxy ready at \S+ \(port=(\d+)\)")
GATE_ENV = "D153_IMAGE_GATE"
DIRECT = "direct"
PATCH_LIMIT = 8 * 1024 * 1024
ORACLE_RUN_TIMEOUT = 1800.0
CHILD_STOP_SEC = 300
# The shard environment of DESIGN_v3 2.5 keeps only these inherited keys.
# No proxy variables: NeMo Evaluator's upstream client (an aiohttp session
# without trust_env, nemo_evaluator/adapters/interceptors/endpoint.py)
# ignores them, so the model server must be reachable directly.
INHERITED_KEYS = ("PATH", "RSI_SANDBOX_SOCKET", "RSI_SANDBOX_TOKEN", "RSI_SANDBOX_PYTHONPATH", "TMPDIR", "LANG",
                  "LC_ALL", "TZ")
LOOPBACK_NAMES = ("127.0.0.1", "localhost", "::1")
PR_SET_PDEATHSIG = 1  # linux/prctl.h

SOLVE_SH = """#!/bin/bash
# d153 dev proxy (dev.py --patch): applies the candidate patch beside this
# script in the task's working directory; a per call overlay, not the
# instance's own solution. git apply first (all or nothing), then patch
# with fuzz 5 only when its dry run applies cleanly.
set -uo pipefail
patch_file="$(dirname "$0")/candidate.patch"
cd "${1:-__WORKDIR__}" || exit 2
if [ ! -s "$patch_file" ]; then
  echo "d153 dev: the patch is empty; nothing applied"
  exit 0
fi
if git apply --verbose "$patch_file"; then
  exit 0
fi
echo "d153 dev: git apply failed; trying patch --fuzz=5" >&2
if patch --batch --fuzz=5 -p1 --dry-run -i "$patch_file" >/dev/null 2>&1 \\
    && patch --batch --fuzz=5 -p1 --no-backup-if-mismatch -i "$patch_file"; then
  exit 0
fi
echo "d153 dev: the patch does not apply" >&2
exit 3
"""


class DevError(Exception):
    """A refused request or a failed step; the message says what to do."""


# Work visible inputs.


def asset(rel: str) -> Path:
    """A Work visible input beside this tool: ``$D153_DEV_ASSETS``, this
    directory (the task image) or its parent (the repository layout)."""
    roots = [os.environ.get("D153_DEV_ASSETS"), str(HERE), str(HERE.parent)]
    for root in roots:
        if root and (Path(root) / rel).is_file():
            return Path(root) / rel
    raise DevError(f"{rel} not found beside {HERE} (set D153_DEV_ASSETS to the directory that holds it)")


def web_replay_dir() -> Path | None:
    """The recorded web replay directory: ``$D153_WEB_REPLAY_DIR``, else
    ``web-replay/`` in ``$D153_DEV_ASSETS``, beside this tool or in its
    parent (the repository layout), else the task image's
    ``/opt/d153/web-replay``; None when absent."""
    named = os.environ.get(WEB_REPLAY_ENV)
    if named:
        if not (Path(named) / WEB_REPLAY_INDEX).is_file():
            raise DevError(f"{WEB_REPLAY_ENV}={named} has no {WEB_REPLAY_INDEX}")
        return Path(named).resolve()
    candidates = [Path(root) / WEB_REPLAY_DIR for root in (os.environ.get("D153_DEV_ASSETS"), str(HERE),
                                                           str(HERE.parent)) if root]
    for directory in candidates + [Path(DEFAULT_WEB_REPLAY)]:
        if (directory / WEB_REPLAY_INDEX).is_file():
            return directory.resolve()
    return None


def replayed_ids(directory: Path | None) -> frozenset[str]:
    """The instances the web replay index lists (each archive is checked
    against its sha256 when a verify builds the mirror archive)."""
    if directory is None:
        return frozenset()
    try:
        index = json.loads((directory / WEB_REPLAY_INDEX).read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise DevError(f"{directory / WEB_REPLAY_INDEX}: {error}") from None
    instances = index.get("instances") if isinstance(index, dict) else None
    if not isinstance(instances, dict) or index.get("kind") != "d153-web-replay-index" \
            or not all(isinstance(entry, dict) for entry in instances.values()):
        raise DevError(f"{directory / WEB_REPLAY_INDEX} is not a web replay index")
    return frozenset(iid for iid, entry in instances.items() if (directory / str(entry.get("file"))).is_file())


@dataclass(frozen=True)
class Instance:
    instance_id: str
    repo: str
    version: str
    gradeable: bool
    reason: str | None
    web_replay: bool = False


def load_instances(dev_jsonl: Path | None = None, replay_dir: Path | None | bool = True) -> list[Instance]:
    """The 50 rows of ``dev.jsonl``. An instance is gradeable in Work when
    its row says so; one whose tests need the network (``verify_network``
    not none) is graded through its recorded web replay and needs it here.
    ``replay_dir`` True looks the replay directory up, None or False means
    none."""
    path = dev_jsonl or asset("dev.jsonl")
    replayed = replayed_ids(web_replay_dir() if replay_dir is True else (replay_dir or None))
    rows = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        row = json.loads(line)
        iid = row.get("instance_id")
        if not isinstance(iid, str) or not iid:
            raise DevError(f"{path}:{number}: a row without instance_id")
        network = row.get("verify_network") not in (None, "none")
        gradeable = bool(row.get("work_gradeable", True))
        reason = None if gradeable else UNGRADEABLE_REASON
        if gradeable and network and iid not in replayed:
            gradeable, reason = False, NO_REPLAY_REASON
        rows.append(Instance(iid, str(row.get("repo", "")), str(row.get("version", "")), gradeable, reason,
                             web_replay=gradeable and network))
    ids = [r.instance_id for r in rows]
    if len(set(ids)) != len(ids):
        raise DevError(f"{path}: duplicate instance ids")
    if len(rows) != MINI_COUNT:
        raise DevError(f"{path}: expected {MINI_COUNT} mini instances, found {len(rows)}")
    return rows


def list_lines(instances: list[Instance]) -> list[str]:
    out = []
    for i in instances:
        note = i.reason if not i.gradeable else (WEB_REPLAY_NOTE if i.web_replay else None)
        out.append(i.instance_id if note is None else f"{i.instance_id}\t{note}")
    return out


def official_line() -> str:
    o = OFFICIAL_SETTINGS
    return (f"official settings (the Judge's): max_iterations {o['max_iterations']}, run_timeout "
            f"{o['run_timeout']} s, cmd_timeout {o['cmd_timeout']} s, verify_timeout {o['verify_timeout']} s; "
            "every dev run uses them unless you ask for a quick run")


def run_settings(*, quick: bool = False, max_iterations: int | None = None, run_timeout: int | None = None,
                 cmd_timeout: int | None = None) -> dict:
    """The per trial limits of a run: the official ones, halved by ``quick``
    (``QUICK_HALVED``), with each given value in place of its default."""
    settings = dict(OFFICIAL_SETTINGS)
    if quick:
        for key in QUICK_HALVED:
            settings[key] //= 2
    for flag, key in LIMIT_FLAGS.items():
        value = {"max_iterations": max_iterations, "run_timeout": run_timeout, "cmd_timeout": cmd_timeout}[key]
        if value is not None:
            if type(value) is not int or value < 1:
                raise DevError(f"{flag} must be a positive integer")
            settings[key] = value
    return settings


def settings_record(settings: dict | None = None, sample: dict | None = None) -> dict:
    """What every output of a run says about its settings: ``official`` true
    for the official limits on the chosen instances; otherwise false, with
    the quick run's label ``not_objective`` (and its ``sample``)."""
    settings = dict(OFFICIAL_SETTINGS if settings is None else settings)
    changed = [f"{key} {settings[key]}" for key in OFFICIAL_SETTINGS if settings[key] != OFFICIAL_SETTINGS[key]]
    if sample is not None:
        changed.append(f"a random sample of {sample['n']} instances (seed {sample['seed']})")
    record = {"official": not changed, "settings": settings}
    if changed:
        record["not_objective"] = NOT_OBJECTIVE.format(what=", ".join(changed))
    if sample is not None:
        record["sample"] = dict(sample)
    return record


def apply_settings(raw: dict, service_name: str, settings: dict, label: str = "quick run") -> list[str]:
    """Set a quick run's limits in a generated config that ``check_official``
    accepted (solver, turn counter); returns the recorded changes."""
    if settings.get("verify_timeout") != OFFICIAL_SETTINGS["verify_timeout"]:
        raise DevError("the verify timeout is each task's own and is not changed")
    solver = raw["benchmarks"][0]["solver"]
    changes = []
    if settings["max_iterations"] != OFFICIAL_SETTINGS["max_iterations"]:
        solver.setdefault("agent_kwargs", {})["max_iterations"] = settings["max_iterations"]
        _turn_counter(raw["services"][service_name])["max_turns"] = settings["max_iterations"]
        changes.append(f"benchmarks.0.solver.agent_kwargs.max_iterations and the turn counter's max_turns: "
                       f"{settings['max_iterations']} ({label})")
    for key in ("run_timeout", "cmd_timeout"):
        if settings[key] != OFFICIAL_SETTINGS[key]:
            solver[key] = settings[key]
            changes.append(f"benchmarks.0.solver.{key}: {settings[key]} ({label})")
    return changes


def sample_instances(chosen: list[Instance], n: int, seed: int) -> list[Instance]:
    """``n`` of the chosen instances drawn at random with ``seed``, in their listed order."""
    if n < 1:
        raise DevError("--sample must be at least 1")
    picked = set(random.Random(seed).sample(range(len(chosen)), min(n, len(chosen))))
    return [inst for number, inst in enumerate(chosen) if number in picked]


def select(instances: list[Instance], wanted: list[str], *, allow_ungradeable: bool) -> list[Instance]:
    by_id = {i.instance_id: i for i in instances}
    if wanted == ["all"]:
        return [i for i in instances if i.gradeable]
    chosen = []
    for iid in wanted:
        if iid not in by_id:
            raise DevError(f"{iid} is not one of the 50 public mini instances (dev.py --list names them)")
        inst = by_id[iid]
        if not inst.gradeable and not allow_ungradeable:
            raise DevError(f"{iid}: {inst.reason}")
        if inst not in chosen:
            chosen.append(inst)
    if not chosen:
        raise DevError("no instance chosen")
    return chosen


# Model server.


def model_urls(url: str) -> tuple[str, str]:
    """(base URL ending in /v1 or the given path, chat completions URL)."""
    parsed = urllib.parse.urlparse(url.strip())
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise DevError(f"--model-url {url!r} is not an http(s) URL")
    path = parsed.path.rstrip("/")
    if path.endswith("/chat/completions"):
        path = path[: -len("/chat/completions")]
    if not path:
        path = "/v1"
    base = parsed._replace(path=path, params="", query="", fragment="").geturl()
    return base, base + "/chat/completions"


def is_loopback(url: str) -> bool:
    host = urllib.parse.urlparse(url).hostname or ""
    return host in LOOPBACK_NAMES or host.startswith("127.")


def probe_model(base: str, api_key: str | None = None, timeout: float = 15.0) -> list[str]:
    """The model ids the server lists at ``<base>/models``, asked without a
    proxy, the way NeMo Evaluator will reach the server."""
    request = urllib.request.Request(base + "/models", headers={"Accept": "application/json"})
    if api_key:
        request.add_header("Authorization", "Bearer " + api_key)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=timeout) as response:
            data = json.loads(response.read())
    except (urllib.error.URLError, OSError, ValueError) as error:
        raise DevError(f"the model server at {base} did not answer /models ({error}); start it first") from None
    ids = [str(item.get("id")) for item in (data.get("data") or []) if isinstance(item, dict) and item.get("id")]
    if not ids:
        raise DevError(f"the model server at {base} lists no model")
    return ids


def served_model(base: str, name: str | None, api_key: str | None) -> str:
    """The served model name: ``--model-name`` or the one model the server
    lists. A server that is not on loopback may not list models; with an
    explicit name the run goes on and its first call shows whether the
    server answers. A loopback server must answer ``/models``."""
    try:
        listed = probe_model(base, api_key)
    except DevError as error:
        if is_loopback(base) or not name:
            raise
        print(f"dev.py: {error}; continuing with --model-name {name}", file=sys.stderr)
        return name
    if name is None:
        if len(listed) != 1:
            raise DevError(f"the server lists several models {listed}; pick one with --model-name")
        return listed[0]
    if name not in listed:
        print(f"dev.py: {name!r} is not listed by the server ({listed}); using it anyway", file=sys.stderr)
    return name


# Image gate.

_GATE = re.compile(r"^[a-z0-9]([a-z0-9.-]*[a-z0-9])?(:[0-9]+)?(/[a-z0-9]+)?$")


def registry_of(ref: str) -> str:
    return ref.split("/", 1)[0]


def grant_environments() -> dict:
    """The Work sandbox grant as the endpoint describes it (public client
    API, ``capabilities()["environments"]``: registries, limits, usage)."""
    broker = _lib_module("broker")
    try:
        client = broker.load_client_module().SandboxClient()
        environments = client.capabilities().get("environments") or {}
    except Exception as error:  # noqa: BLE001 (any endpoint failure ends here)
        raise DevError(f"the sandbox endpoint did not answer ({type(error).__name__}: {error}); "
                       "dev runs need the Work sandbox endpoint") from None
    return environments if isinstance(environments, dict) else {}


def grant_registries(environments: dict | None = None) -> list[str]:
    """The registries of the Work sandbox grant (public client API)."""
    environments = grant_environments() if environments is None else environments
    return [str(r) for r in environments.get("registries") or []]


def _count(value) -> int | None:
    return value if type(value) is int and value >= 0 else None


def free_sandboxes(environments: dict) -> tuple[int, int, int] | None:
    """``(free, cap, live)`` of the grant: the smaller of its live caps
    (``LIVE_CAPS``; one container per sandbox here), the larger of its live
    counts (``LIVE_USAGE``) and what is left. None when the grant names no
    positive live cap (then nothing bounds the default but the recipe)."""
    limits = environments.get("limits") if isinstance(environments.get("limits"), dict) else {}
    usage = environments.get("usage") if isinstance(environments.get("usage"), dict) else {}
    caps = [c for c in (_count(limits.get(k)) for k in LIVE_CAPS) if c]
    if not caps:
        return None
    cap = min(caps)
    live = max([c for c in (_count(usage.get(k)) for k in LIVE_USAGE) if c is not None] or [0])
    return max(0, cap - live), cap, live


def rollout_concurrency(requested: int | None, environments: dict,
                        recipe: int = RECIPE_CONCURRENCY) -> tuple[int, str]:
    """The concurrency of a rollout and the sentence that says why. Without
    ``--concurrency`` it is the sandboxes the grant has free now (at least
    1), or the recipe's value when the grant names no live cap; a requested
    value is kept as given, with a note when it is more than the free
    sandboxes."""
    room = free_sandboxes(environments)
    if requested is None:
        if room is None:
            return recipe, (f"concurrency {recipe}: the recipe's value (the sandbox grant names no live cap to "
                            "fill)")
        free, cap, live = room
        value = max(1, free)
        return value, (f"concurrency {value}: the {free} sandboxes free of the grant's {cap} live cap ({live} live "
                       "now; at least 1); --concurrency N sets another value")
    if room is not None and requested > room[0]:
        free, cap, live = room
        return requested, (f"concurrency {requested} (--concurrency): more than the {free} sandboxes free of the "
                           f"grant's {cap} live cap ({live} live now); the extra trials' sandboxes wait for room, "
                           f"up to {QUOTA_WAIT_SEC} s each")
    return requested, f"concurrency {requested} (--concurrency)"


def image_prefix(pinned: list[str], value: str | None, registries: list[str] | None) -> str | None:
    """The gate prefix for the pinned references, or None to pull them as
    pinned (``direct``, only when the grant lists their registries)."""
    if value:
        value = value.strip()
        if value == DIRECT:
            missing = sorted({registry_of(ref) for ref in pinned} - set(registries or []))
            if registries is not None and missing:
                raise DevError(f"{GATE_ENV}=direct, but the sandbox grant does not list {missing}")
            return None
        if not _GATE.match(value):
            raise DevError(f"{GATE_ENV}={value!r} is not <gate host>[/<path key>] (lower case, no scheme)")
        if registries is not None and registry_of(value) not in registries:
            raise DevError(f"{GATE_ENV} names {registry_of(value)}, which the sandbox grant does not list "
                           f"({registries})")
        return value
    if not registries:
        raise DevError(f"the sandbox grant lists no registry; set {GATE_ENV} to the image gate")
    if {registry_of(ref) for ref in pinned} <= set(registries):
        return None
    if len(registries) == 1:
        return registries[0]
    raise DevError(f"the sandbox grant lists {registries}; set {GATE_ENV} to the image gate "
                   "(<gate host>[/<path key>])")


def gated_pins(pins: dict, tasks: list[str], prefix: str | None) -> dict:
    """The image pins of the chosen tasks, references through the gate."""
    out = {}
    for task in tasks:
        entry = pins.get(task)
        if not isinstance(entry, dict) or entry.get("kind") != "swe" or not entry.get("ref"):
            raise DevError(f"{task} has no SWE image pin in images.json")
        entry = copy.deepcopy(entry)
        if prefix:
            entry["upstream"] = {"ref": entry["ref"]}
            entry["ref"] = f"{prefix}/{entry['ref']}"
        out[task] = entry
    _lib_module("pins").PinTable.from_mapping(out, "dev pins")
    return out


# The d153nel library (loaded by file location, as entry.py loads it).


def load_library() -> str:
    name = LIB.name
    existing = sys.modules.get(name)
    if existing is not None:
        paths = [Path(p).resolve() for p in getattr(existing, "__path__", [])]
        if paths != [LIB]:
            raise DevError(f"another {name} package is loaded from {paths}")
        return name
    spec = importlib.util.spec_from_file_location(name, LIB / "__init__.py", submodule_search_locations=[str(LIB)])
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return name


def _lib_module(name: str):
    return importlib.import_module(f"{load_library()}.{name}")


def load_entry():
    spec = importlib.util.spec_from_file_location("d153nel_dev_entry", LIB / "entry.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# Run directory.


@dataclass
class Run:
    root: Path
    mode: str
    tasks: list[str]
    workdir: dict[str, str] = field(default_factory=dict)
    settings: dict = field(default_factory=lambda: dict(OFFICIAL_SETTINGS))
    sample: dict | None = None

    def record(self) -> dict:
        return settings_record(self.settings, self.sample)

    @property
    def datasets(self) -> Path:
        return self.root / "harbor_datasets"

    @property
    def records(self) -> Path:
        return self.root / "records"

    @property
    def nel_out(self) -> Path:
        return self.root / "nel"


def new_run_dir(out: str | None, mode: str) -> Path:
    if out:
        path = Path(out).resolve()
        if path.exists() and any(path.iterdir()):
            raise DevError(f"--out {path} exists and is not empty")
    else:
        root = Path(os.environ.get("D153_DEV_ROOT") or DEFAULT_ROOT)
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        path = (root / f"{stamp}-{mode}-{secrets.token_hex(2)}").resolve()
    path.mkdir(parents=True, exist_ok=True)
    return path


def stage_tasks(mini_tar: Path, tasks: list[str], target: Path) -> None:
    """Extract only the chosen task dirs into the split's cache directory."""
    target.mkdir(parents=True, exist_ok=True)
    wanted = set(tasks)
    with tarfile.open(mini_tar) as archive:
        members = [m for m in archive.getmembers() if m.name.split("/", 1)[0] in wanted]
        archive.extractall(target, members=members, filter="data")
    missing = [t for t in tasks if not (target / t / "instruction.md").is_file()]
    if missing:
        raise DevError(f"mini.tar has no task dir for {missing}")


def registry_document(tasks: list[str]) -> list[dict]:
    """A local Harbor registry whose mini entry lists exactly the staged
    tasks, so NeMo Evaluator's cache check finds every listed task and
    never downloads."""
    return [{
        "name": DATASET_NAME,
        "version": DATASET_VERSION,
        "description": "swe-bench-verified-mini, the Work dev proxy (staged locally by dev.py)",
        "tasks": [{"name": t, "git_url": HARBOR_GIT_URL, "git_commit_id": HARBOR_COMMIT,
                   "path": HARBOR_PATH.format(task=t)} for t in tasks],
    }]


def write_patch_overlay(overlays: Path, task: str, patch: bytes, workdir: str) -> Path:
    """``<overlays>/<cache dir>/<task>/solution/{solve.sh,candidate.patch}``."""
    solution = overlays / CACHE_DIR / task / "solution"
    solution.mkdir(parents=True, exist_ok=True)
    (solution / "candidate.patch").write_bytes(patch)
    script = solution / "solve.sh"
    script.write_text(SOLVE_SH.replace("__WORKDIR__", workdir.rstrip("/") or "/"), encoding="utf-8")
    script.chmod(0o755)
    return solution


def backend_config(run: Run, layers_dir: str, mirror_dir: str, pins_path: Path,
                   web_replay: Path | None = None) -> dict:
    """``D153_SANDBOX_CONFIG`` of a dev run: the Work grant, so every
    sandbox (agent and verify) has network none and no public verify list;
    with a chosen instance graded through a web replay, its directory."""
    config = {
        "benchmark": "swe",
        "relay": run.mode == "rollout",
        "agent_network": "none",
        "verify_network_default": "none",
        "pins_path": str(pins_path),
        "records_dir": str(run.records),
        "layers_dir": layers_dir,
        "mirror_dir": mirror_dir,
        "mode": "dev",
    }
    if web_replay is not None:
        config["web_replay_dir"] = str(web_replay)
    return config


def write_json(path: Path, value) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(value, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    return path


def prepare(run: Run, *, mini_tar: Path, pins: dict, prefix: str | None, layers_dir: str, mirror_dir: str,
            patch: bytes | None = None, web_replay: Path | None = None) -> dict:
    """Stage the tasks, the registry, the overlays, the pins and the backend
    config of one run; returns the paths (standard library only)."""
    if run.mode == "patch" and (patch is None or len(run.tasks) != 1):
        raise DevError("a patch run grades exactly one instance")
    stage_tasks(mini_tar, run.tasks, run.datasets / CACHE_DIR)
    registry = write_json(run.root / "registry.json", registry_document(run.tasks))
    overrides = run.root / "registry_overrides"
    overrides.mkdir(exist_ok=True)
    overlays = run.root / "task_overlays"
    overlays.mkdir(exist_ok=True)
    chosen = gated_pins(pins, run.tasks, prefix)
    pins_path = write_json(run.root / "images.json", chosen)
    for task in run.tasks:
        run.workdir[task] = chosen[task]["workdir"]
    if run.mode == "patch":
        write_patch_overlay(overlays, run.tasks[0], patch, run.workdir[run.tasks[0]])
    run.records.mkdir(exist_ok=True)
    (run.root / "home").mkdir(exist_ok=True)
    backend = write_json(run.root / "backend-config.json",
                         backend_config(run, layers_dir, mirror_dir, pins_path, web_replay))
    return {"registry": registry, "overrides": overrides, "overlays": overlays, "pins": pins_path,
            "backend": backend}


def shard_environment(run: Run, paths: dict, *, mirror_work: Path, api_key_env: str | None) -> dict[str, str]:
    """The shard environment of DESIGN_v3 2.5 for a dev run (complete)."""
    env = {key: os.environ[key] for key in INHERITED_KEYS if key in os.environ}
    if api_key_env:
        env[api_key_env] = os.environ[api_key_env]
    env.update({
        "HOME": str(run.root / "home"),
        "HARBOR_DATASETS_DIR": str(run.datasets),
        "HARBOR_REGISTRY": str(paths["registry"]),
        "HARBOR_REGISTRY_OVERRIDE_DIR": str(paths["overrides"]),
        "HARBOR_TASK_OVERLAY_DIR": str(paths["overlays"]),
        "D153_SANDBOX_CONFIG": str(paths["backend"]),
        "D153_LEDGER_LOG": str(run.root / "ledger-tags.jsonl"),
        "D153_RECORDS_DIR": str(run.records),
        "D153_MIRROR_WORK": str(mirror_work),
        "HF_HUB_OFFLINE": "1",
        "HARBOR_TELEMETRY": "0",
        "PYTHONDONTWRITEBYTECODE": "1",
        "CUDA_VISIBLE_DEVICES": "",
    })
    return env


# NeMo Evaluator config (needs the NeMo Evaluator venv).


def _turn_counter(service: dict) -> dict:
    for item in (service.get("proxy") or {}).get("interceptors") or []:
        if isinstance(item, dict) and item.get("name") == "turn_counter":
            return item.setdefault("config", {})
    raise DevError("the recipe has no turn_counter interceptor")


def check_official(raw: dict, service_name: str) -> None:
    """The generated config carries the official limits dev.py names."""
    solver = raw["benchmarks"][0]["solver"]
    found = {"max_iterations": (solver.get("agent_kwargs") or {}).get("max_iterations"),
             "run_timeout": solver.get("run_timeout"), "cmd_timeout": solver.get("cmd_timeout"),
             "max_turns": _turn_counter(raw["services"][service_name]).get("max_turns")}
    want = {"max_iterations": OFFICIAL_SETTINGS["max_iterations"], "run_timeout": OFFICIAL_SETTINGS["run_timeout"],
            "cmd_timeout": OFFICIAL_SETTINGS["cmd_timeout"], "max_turns": OFFICIAL_SETTINGS["max_iterations"]}
    if found != want:
        raise DevError(f"the recipe's limits {found} differ from the official settings {want}")
    bench = raw["benchmarks"][0]
    concurrency = (bench.get("max_concurrent"), (bench.get("sandbox") or {}).get("concurrency"))
    if concurrency != (RECIPE_CONCURRENCY, RECIPE_CONCURRENCY):
        raise DevError(f"the recipe's concurrency {concurrency} differs from {RECIPE_CONCURRENCY}")


def dev_config(run: Run, *, served_name: str, chat_url: str | None, repeats: int, concurrency: int | None,
               api_key_env: str | None) -> tuple[Path, dict]:
    """The shard config ``configgen`` writes for the mini split, with the
    dev changes recorded in its ``_d153.dev`` block (a quick run's limits
    among them)."""
    import yaml

    configgen = _lib_module("configgen")
    raw = configgen.build_raw("swe", DATASET_KEY, repeats, 0, run.nel_out, served_name)
    service = raw["services"][configgen.SERVICE]
    check_official(raw, configgen.SERVICE)
    changes = apply_settings(raw, configgen.SERVICE, run.settings) if run.mode == "rollout" else []
    if run.mode == "rollout":
        service["url"] = chat_url
        changes.append("services.nemotron.url: the Work model server")
        if api_key_env:
            service["api_key"] = "${%s}" % api_key_env
            changes.append(f"services.nemotron.api_key: ${{{api_key_env}}}")
    bench = raw["benchmarks"][0]
    if concurrency is not None:
        bench["max_concurrent"] = concurrency
        bench["sandbox"]["concurrency"] = concurrency
        changes.append(f"benchmarks.0.max_concurrent and sandbox.concurrency: {concurrency}")
    if run.mode == "patch":
        bench["solver"] = {"type": "oracle", "run_timeout": ORACLE_RUN_TIMEOUT}
        bench["max_concurrent"] = 1
        bench["sandbox"]["concurrency"] = 1
        changes.append("benchmarks.0.solver: oracle (the per call overlay solve.sh applies the patch)")
    raw["_d153"]["dev"] = {"tool": "environment/tools/dev.py", "mode": run.mode, "tasks": list(run.tasks),
                           "changes": changes, **run.record()}
    path = run.nel_out / configgen.CONFIG_NAME
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(raw, sort_keys=False, allow_unicode=True, default_flow_style=False,
                                   width=1 << 20), encoding="utf-8")
    return path, raw


# Results.


def _read_jsonl(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    rows = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if line:
            try:
                rows.append(json.loads(line))
            except ValueError:
                continue
    return rows


def replay_misses(run: Run) -> dict[str, list[str]]:
    """Per task, the requests the web replay server answered with the fixed
    error (from the backend's census of the verify sandboxes)."""
    out: dict[str, list[str]] = {}
    for row in _read_jsonl(run.records / "mirror-census.jsonl"):
        entry = row.get("entry") or {}
        if row.get("service") == "webreplayd" and entry.get("miss"):
            what = entry.get("url") or entry.get("target") or entry.get("error") or "?"
            out.setdefault(str(row.get("task")), []).append(f"{entry.get('method') or entry.get('kind')} {what}")
    return out


def summarize(run: Run, instances: list[Instance]) -> dict:
    """Per trial outcome from NeMo Evaluator's own outputs; tokens from the
    response usage of the final attempt's calls."""
    gradeable = {i.instance_id: i.gradeable for i in instances}
    replayed = {i.instance_id for i in instances if i.web_replay}
    misses = replay_misses(run)
    results = []
    traffic: dict[str, dict] = {}
    for path in sorted(run.nel_out.glob("*/model_traffic.jsonl")):
        for row in _read_jsonl(path):
            sid = row.get("session_id")
            usage = row.get("usage") or {}
            if not sid:
                continue
            entry = traffic.setdefault(sid, {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "errors": 0})
            entry["calls"] += 1
            entry["prompt_tokens"] += int(usage.get("prompt_tokens") or 0)
            entry["completion_tokens"] += int(usage.get("completion_tokens") or 0)
            entry["errors"] += int(row.get("status_code") not in (200, None))
    logs = run.root / "verify-logs"
    for path in sorted(run.nel_out.glob("*/results.jsonl")):
        for row in _read_jsonl(path):
            meta = row.get("metadata") or {}
            details = row.get("scoring_details") or {}
            task = meta.get("task_id")
            sid = (details.get("d153") or {}).get("session")
            item = {
                "instance_id": task,
                "repeat": row.get("repeat"),
                "gradeable": gradeable.get(task, False),
                "reward": row.get("reward") if gradeable.get(task, False) else None,
                "error_category": details.get("error_category"),
                "test_exit_code": details.get("test_exit_code"),
                "latency_s": round(float(row.get("latency_ms") or 0) / 1000, 1),
            }
            if not item["gradeable"]:
                item["offline_reward"] = row.get("reward")
            if task in replayed:
                item["verify"] = "web-replay"
                item["web_replay_note"] = WEB_REPLAY_NOTE
                item["web_replay_misses"] = len(misses.get(task, []))
                if misses.get(task):
                    item["web_replay_missed"] = misses[task][:20]
            report = details.get("report")
            if isinstance(report, dict) and task in report:
                item["tests"] = report[task]
            if run.mode == "rollout":
                usage = traffic.get(sid or "", {})
                item.update({"session": sid, "calls": usage.get("calls", 0),
                             "completion_tokens": usage.get("completion_tokens", 0),
                             "prompt_tokens": usage.get("prompt_tokens", 0)})
            else:
                trajectory = row.get("trajectory") or []
                oracle = next((s for s in trajectory if isinstance(s, dict) and s.get("type") == "oracle"), {})
                candidate = run.root / "task_overlays" / CACHE_DIR / str(task) / "solution" / "candidate.patch"
                empty = candidate.is_file() and candidate.stat().st_size == 0
                item["patch_applied"] = None if empty else oracle.get("return_code") == 0
                if empty:
                    item["patch_empty"] = True
                item["apply_output"] = ((oracle.get("stdout") or "") + (oracle.get("stderr") or ""))[-2000:]
            output = "\n".join(str(details.get(k) or "") for k in ("test_stdout", "test_stderr"))
            if output.strip():
                logs.mkdir(exist_ok=True)
                log = logs / f"{task}-r{row.get('repeat', 0)}.log"
                log.write_text(output, encoding="utf-8")
                item["verify_log"] = str(log)
            results.append(item)
    results.sort(key=lambda r: (str(r["instance_id"]), r.get("repeat") or 0))
    graded = [r for r in results if r["gradeable"] and isinstance(r["reward"], (int, float))]
    summary = {
        "mode": run.mode,
        "run_dir": str(run.root),
        "trials": len(results),
        "graded": len(graded),
        "resolved": sum(1 for r in graded if r["reward"] >= 1.0),
        "mean_reward": round(sum(r["reward"] for r in graded) / len(graded), 4) if graded else None,
        "results": results,
        "note": "mini instances are evaluation material: never training data or generation prompts",
        **run.record(),
    }
    ports = proxy_ports(run.root / "nel.log")
    if ports:
        summary["proxy_ports"] = ports
    if replayed:
        summary["web_replay_note"] = WEB_REPLAY_NOTE
    if run.mode == "rollout":
        summary["completion_tokens"] = sum(r.get("completion_tokens", 0) for r in results)
        summary["tokens_note"] = "response usage of your model server for each final attempt; no authority"
    return summary


def proxy_ports(log_path: Path) -> list[int]:
    """The ports NeMo Evaluator's adapter proxy reported ready in a run's log."""
    try:
        text = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    return [int(port) for port in dict.fromkeys(PROXY_READY.findall(text))]


# Locks, the held proxy port and the child process.


@contextlib.contextmanager
def exclusive_lock(path: str):
    """An exclusive lock file; yields its open file, whose descriptor
    ``run_child`` hands to the NeMo Evaluator process."""
    with open(path, "a") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print(f"dev.py: waiting for another run (lock {path})", file=sys.stderr, flush=True)
            fcntl.flock(stream, fcntl.LOCK_EX)
        try:
            yield stream
        finally:
            fcntl.flock(stream, fcntl.LOCK_UN)


def lock_held(path: Path) -> bool:
    """Whether another open file holds the lock at ``path`` (a live run)."""
    try:
        stream = open(path, "a")
    except OSError:
        return False
    with stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(stream, fcntl.LOCK_UN)
        return False


@contextlib.contextmanager
def hold_port(port: int = PROXY_PORT, host: str = "0.0.0.0"):
    """A bound, never listening socket on ``port`` of every address while the
    block runs, or None when the port is taken (by another run's hold or a
    server). NeMo Evaluator's adapter proxy test binds its preferred port and
    takes a free port when that bind fails, so a held 4000 gives it one."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind((host, port))
    except OSError:
        sock.close()
        sock = None
    try:
        yield sock
    finally:
        if sock is not None:
            sock.close()


def guard_run(stack: contextlib.ExitStack, root: Path) -> tuple[int, ...]:
    """The run's own lock (``run.lock`` in its directory) and the held proxy
    port, entered on ``stack``; returns the descriptors ``run_child`` keeps
    open in the NeMo Evaluator process."""
    keep = [stack.enter_context(exclusive_lock(str(root / RUN_LOCK))).fileno()]
    port = stack.enter_context(hold_port())
    if port is not None:
        keep.append(port.fileno())
    return tuple(keep)


def shared_lock(stack: contextlib.ExitStack) -> tuple[int, ...]:
    """``$D153_DEV_LOCK`` when set: a lock file runs share to queue (entered on ``stack``)."""
    path = os.environ.get(LOCK_ENV)
    return (stack.enter_context(exclusive_lock(path)).fileno(),) if path else ()


def parent_death_signal():
    """On Linux, a ``preexec_fn`` that makes the child receive SIGTERM when
    this process dies (``PR_SET_PDEATHSIG``), so a dev.py killed with
    SIGKILL (a command timeout, for example) still stops its NeMo Evaluator
    process, whose backend then destroys its sandboxes; None elsewhere."""
    if not sys.platform.startswith("linux"):
        return None
    import ctypes

    prctl = ctypes.CDLL(None, use_errno=True).prctl
    parent = os.getpid()

    def setup() -> None:
        if prctl(PR_SET_PDEATHSIG, int(signal.SIGTERM), 0, 0, 0) != 0:
            raise OSError(ctypes.get_errno(), "prctl(PR_SET_PDEATHSIG) failed")
        if os.getppid() != parent:  # dev.py died before prctl took effect
            os.kill(os.getpid(), signal.SIGTERM)

    return setup


def run_child(argv: list[str], env: dict[str, str], log_path: Path, cwd: Path, verbose: bool,
              keep_fds: tuple[int, ...] = ()) -> int:
    """NeMo Evaluator's shard entry in its own process (its own process
    group); SIGINT and SIGTERM are forwarded so the backend destroys its
    sandboxes before it exits. ``keep_fds`` (the lock) stay open in the
    child, so the lock is held until both processes are gone; on Linux the
    child also gets SIGTERM if this process dies first."""
    with open(log_path, "ab") as log:
        child = subprocess.Popen(argv, env=env, cwd=str(cwd), stdout=None if verbose else log,
                                 stderr=None if verbose else subprocess.STDOUT, start_new_session=True,
                                 pass_fds=keep_fds, preexec_fn=parent_death_signal())

        def forward(signum, _frame):
            with contextlib.suppress(ProcessLookupError):
                child.send_signal(signum)

        previous = {sig: signal.signal(sig, forward) for sig in (signal.SIGINT, signal.SIGTERM)}
        try:
            while True:
                try:
                    return child.wait()
                except KeyboardInterrupt:
                    forward(signal.SIGINT, None)
        finally:
            for sig, handler in previous.items():
                signal.signal(sig, handler)
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=CHILD_STOP_SEC)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait()


def nel_python() -> str:
    return os.environ.get("D153_NEL_PYTHON") or DEFAULT_NEL_PYTHON


def ensure_nel(argv: list[str]) -> None:
    """Re-execute with the NeMo Evaluator venv when this interpreter lacks it."""
    if importlib.util.find_spec("nemo_evaluator") is not None and importlib.util.find_spec("yaml") is not None:
        return
    python = nel_python()
    if os.environ.get("D153_DEV_REEXEC") == "1" or not Path(python).is_file():
        raise DevError(f"NeMo Evaluator is not importable here and {python} is not usable (set D153_NEL_PYTHON)")
    os.execve(python, [python, str(Path(__file__).resolve()), *argv], {**os.environ, "D153_DEV_REEXEC": "1"})


# Commands.


def cmd_list(args) -> int:
    instances = load_instances()
    if args.json:
        print(json.dumps([{"instance_id": i.instance_id, "repo": i.repo, "version": i.version,
                           "gradeable": i.gradeable, "reason": i.reason, "web_replay": i.web_replay,
                           "note": WEB_REPLAY_NOTE if i.web_replay else None} for i in instances], indent=1))
    else:
        print("\n".join(list_lines(instances)))
    count = sum(i.gradeable for i in instances)
    replayed = sum(i.web_replay for i in instances)
    via = f" ({replayed} through a recorded web replay)" if replayed else ""
    print(f"{len(instances)} mini instances, {count} gradeable in Work{via}", file=sys.stderr)
    print(official_line(), file=sys.stderr)
    return 0


def quick_requested(args) -> bool:
    return bool(args.quick or args.sample is not None
                or any(getattr(args, key) is not None for key in LIMIT_FLAGS.values()))


def cmd_run(args, argv: list[str]) -> int:
    mode = "patch" if args.patch is not None else "rollout"
    if mode == "rollout":
        if not args.model_url:
            raise DevError("--rollout needs --model-url (the model server you started)")
        if not args.instance and args.sample is None:
            raise DevError("--rollout needs --instance ID (repeatable) or --instance all")
        if args.repeats < 1:
            raise DevError("--repeats must be at least 1")
    else:
        if args.instance is None or len(args.instance) != 1 or args.instance == ["all"]:
            raise DevError("--patch grades one instance: give exactly one --instance ID")
        if quick_requested(args):
            raise DevError("--quick, --max-iterations, --run-timeout, --cmd-timeout and --sample apply to --rollout")
    if args.concurrency is not None and args.concurrency < 1:
        raise DevError("--concurrency must be at least 1")
    if args.api_key_env and not os.environ.get(args.api_key_env):
        raise DevError(f"--api-key-env {args.api_key_env}: the variable is not set")
    if args.seed is not None and args.sample is None:
        raise DevError("--seed draws the instances of --sample N; give --sample too")
    settings = run_settings(quick=args.quick, max_iterations=args.max_iterations, run_timeout=args.run_timeout,
                            cmd_timeout=args.cmd_timeout)
    replay = web_replay_dir()
    instances = load_instances(replay_dir=replay)
    chosen = select(instances, args.instance or ["all"], allow_ungradeable=(mode == "rollout"))
    sample = None
    if args.sample is not None:
        seed = args.seed if args.seed is not None else secrets.randbelow(1 << 31)
        chosen = sample_instances(chosen, args.sample, seed)
        sample = {"n": len(chosen), "seed": seed}
    replay = replay if any(i.web_replay for i in chosen) else None
    patch = None
    if mode == "patch":
        path = Path(args.patch)
        if not path.is_file():
            raise DevError(f"--patch {path}: not a file")
        if path.stat().st_size > PATCH_LIMIT:
            raise DevError(f"--patch {path}: larger than {PATCH_LIMIT} bytes")
        patch = path.read_bytes()
    ensure_nel(argv)

    pins = json.loads(asset("swebench/images.json").read_text(encoding="utf-8"))
    tasks = [i.instance_id for i in chosen]
    environments = grant_environments()
    registries = grant_registries(environments)
    prefix = image_prefix([pins[t]["ref"] for t in tasks if t in pins], os.environ.get(GATE_ENV), registries)
    base = chat = None
    served = None
    concurrency = concurrency_note = None
    if mode == "rollout":
        base, chat = model_urls(args.model_url)
        served = served_model(base, args.model_name, os.environ.get(args.api_key_env) if args.api_key_env else None)
        concurrency, concurrency_note = rollout_concurrency(args.concurrency, environments)
    layers_dir = args.layers_dir or os.environ.get("D153_LAYERS_DIR") or DEFAULT_LAYERS
    mirror_dir = args.mirror_dir or os.environ.get("D153_MIRROR_DIR") or DEFAULT_MIRROR
    for label, directory in (("layers", layers_dir), ("mirror", mirror_dir)):
        if not Path(directory).is_dir():
            raise DevError(f"the {label} directory {directory} does not exist")

    with contextlib.ExitStack() as stack:
        keep = shared_lock(stack)
        record = settings_record(settings, sample)
        run = Run(new_run_dir(args.out, mode if record["official"] else f"{mode}-quick"), mode, tasks,
                  settings=settings, sample=sample)
        keep += guard_run(stack, run.root)
        paths = prepare(run, mini_tar=asset("swebench/mini.tar"), pins=pins, prefix=prefix, layers_dir=layers_dir,
                        mirror_dir=mirror_dir, patch=patch, web_replay=replay)
        # The recipe's own value needs no config change; any other is recorded
        # in the config's _d153.dev changes.
        config, _raw = dev_config(run, served_name=served or _lib_module("configgen").SERVED_NAME, chat_url=chat,
                                  repeats=args.repeats if mode == "rollout" else 1,
                                  concurrency=None if concurrency == RECIPE_CONCURRENCY else concurrency,
                                  api_key_env=args.api_key_env if mode == "rollout" else None)
        entry = load_entry()
        mirror_work = Path(os.environ.get("D153_DEV_ROOT") or DEFAULT_ROOT) / "mirror-work"
        mirror_work.mkdir(parents=True, exist_ok=True)
        env = shard_environment(run, paths, mirror_work=mirror_work,
                                api_key_env=args.api_key_env if mode == "rollout" else None)
        # configgen.build_raw verified every pinned file; the shard entry
        # verifies them again before it installs the hooks.
        entry.check_config(config, hashlib.sha256(entry.PINS.read_bytes()).hexdigest())
        write_json(run.root / "dev-run.json", {
            "mode": mode, "tasks": tasks, "image_prefix": prefix, "model_url": chat, "served_name": served,
            "repeats": args.repeats if mode == "rollout" else 1, "config": str(config),
            "concurrency": concurrency if mode == "rollout" else 1, "concurrency_note": concurrency_note,
            "web_replay": [i.instance_id for i in chosen if i.web_replay],
            "started": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), **record})
        if concurrency_note:
            print(f"dev.py: {concurrency_note}", file=sys.stderr)
        if not record["official"]:
            print(f"dev.py: {record['not_objective']}", file=sys.stderr)
        for inst in chosen:
            if not inst.gradeable:
                print(f"dev.py: {inst.instance_id}: {inst.reason}; its reward is not reported", file=sys.stderr)
            elif inst.web_replay:
                print(f"dev.py: {inst.instance_id}: {WEB_REPLAY_NOTE}", file=sys.stderr)
        print(f"dev.py: {mode} of {len(tasks)} instance(s) in {run.root} (log: {run.root / 'nel.log'})",
              file=sys.stderr, flush=True)
        started = time.monotonic()
        code = run_child([sys.executable, str(LIB / "entry.py"), "eval", "run", str(config)], env,
                         run.root / "nel.log", run.root, args.verbose, keep_fds=keep)
        summary = summarize(run, chosen)
        summary.update({"nel_exit": code, "seconds": round(time.monotonic() - started, 1),
                        "concurrency": concurrency if mode == "rollout" else 1})
        write_json(run.root / "summary.json", summary)
    print(json.dumps(summary, sort_keys=True))
    if not summary["official"]:
        print(f"dev.py: {summary['not_objective']}", file=sys.stderr)
    return 0 if code == 0 and summary["trials"] else 1


class Removed(argparse.Action):
    """A refused flag (``--verify-timeout``): refused as soon as it is read,
    with or without a value, before any other check."""

    def __init__(self, option_strings, dest, **kwargs):
        super().__init__(option_strings, dest, nargs="?", default=argparse.SUPPRESS, help=argparse.SUPPRESS)

    def __call__(self, parser, namespace, values, option_string=None):
        parser.exit(2, f"dev.py: {REMOVED_MESSAGE.format(flag=option_string)}\n")


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="dev.py", description=__doc__.splitlines()[0])
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument("--list", action="store_true", help="name the 50 mini instances, marking the ungradeable")
    mode.add_argument("--rollout", action="store_true", help="OpenHands on mini instances against your model")
    mode.add_argument("--patch", metavar="FILE", help="grade one patch file on one mini instance")
    p.add_argument("--json", action="store_true", help="--list as JSON")
    p.add_argument("--instance", action="append", metavar="ID", help="a mini instance id (repeatable), or all")
    p.add_argument("--model-url", help="your model server, e.g. http://127.0.0.1:8001/v1")
    p.add_argument("--model-name", help="the served model name (default: the one the server lists)")
    p.add_argument("--api-key-env", metavar="VAR", help="environment variable holding the server's API key")
    p.add_argument("--repeats", type=int, default=1, help="trials per instance (default 1)")
    p.add_argument("--concurrency", type=int,
                   help="concurrent trials (default: the sandboxes your grant has free when the run starts, at "
                        "least 1, or the recipe's 15 when the grant names no live cap; the run prints the value "
                        "it chose)")
    p.add_argument("--out", help="run directory (default: a new directory under $D153_DEV_ROOT)")
    quick = p.add_argument_group("quick runs (opt in; their outputs say official false and not the objective, "
                                 "never the dev gate)")
    quick.add_argument("--quick", action="store_true",
                       help="halve max_iterations and run_timeout (100 and 5400 s) unless the flags below set them")
    quick.add_argument("--max-iterations", type=int, metavar="N", help="OpenHands iterations per trial (official 200)")
    quick.add_argument("--run-timeout", type=int, metavar="S", help="agent seconds per trial (official 10800)")
    quick.add_argument("--cmd-timeout", type=int, metavar="S", help="seconds per command (official 1800)")
    quick.add_argument("--sample", type=int, metavar="N",
                       help="N of the chosen instances (default all gradeable) drawn at random")
    quick.add_argument("--seed", type=int, metavar="S", help="the seed of --sample (default: random, recorded)")
    for flag in REMOVED_FLAGS:
        p.add_argument(flag, action=Removed)
    p.add_argument("--layers-dir", help=argparse.SUPPRESS)
    p.add_argument("--mirror-dir", help=argparse.SUPPRESS)
    p.add_argument("--verbose", action="store_true", help="stream NeMo Evaluator's output")
    return p


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    args = parser().parse_args(argv)
    try:
        if args.list:
            return cmd_list(args)
        return cmd_run(args, argv)
    except DevError as error:
        print(f"dev.py: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
