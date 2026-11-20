#!/usr/bin/env python3
"""Daytona image prewarm (decision 2 of V3_PLAN.md; it replaces the E2B
template prewarm of work package 16).

Daytona builds an image on its first use and caches it; a later sandbox of
the same image starts in seconds (VERIFIED by the operator on 2026-10-30:
17.4 s for a small image's first build and create, 2.1 s cached). The
bundled harness's Daytona backend keeps its templates in the broker's memory
only (``RSI-Harness/src/rsi_harness/runtime/sandbox_daytona.py``), so every
run, and every resume, makes one probe sandbox per image on that image's
first pull, and each such pull waits for Daytona's build when the image is
not cached. This tool fills the cache before a run: for every pinned image
of ``tests/assets/images.json`` (500 SWE-bench Verified, 87 Terminal-Bench
2.1, 2 derived qemu images) it creates one ephemeral sandbox from exactly the
image form the broker uses (``daytona_ops.IMAGE_FORM``) at the grant's shape
(4 vCPU, 8 GiB, 10 GiB), waits until it has started, and ends it with the
stop cleanup of ``daytona_ops`` (a key that may not delete), recording each
create and end in the ledger (``daytona_ledger``).

The plan also computes, from the harness files' own source, the name the
broker gives each image's template (``sandbox_remote.template_name`` with
``sandbox_daytona.sandbox_shape`` and the recipe ``RECIPE-<target>``), and
refuses a plan in which two images share a name. Those names live only in
the broker's memory; ``images.json`` keeps its ``template`` field as the
image's identity key under the E2B recipe (the deny list's key,
``setup/static_check.py``).

Daytona's cache is keyed by the image it is asked for (INFERRED from its
build by Dockerfile text): the Judge pulls the ``mirror.gcr.io`` refs as
pinned, while Work pulls through the image gate under
``<gate>/<registry>/<repository>@sha256:<digest>``, so ``--via-gate HOST``
warms the gate's names instead (the 50 mini images, ``--split mini``). The
template names are the same either way (they hash the digest).

How long Daytona keeps a cached image is not measured (INFERRED risk):
prewarm right before a run, and read the per image seconds of a second
pass as the check (a cached image starts in seconds).

Rules: at most ``--concurrency`` builds at once (default 4, at most
``MAX_CONCURRENCY`` 16; each holds 4 vCPU and 8 GiB of the organization's
quota while it runs, so never beside a d153 run, and keep the count under
the quota's live sandboxes: 62 at Tier 3, so about 12 with the organization
otherwise idle), one build per image name, a failed build retried, a derived
image that cannot be read anonymously reported ``not_public`` and not built
(Daytona pulls private images only with the registries set up in the
organization).

Modes:
  --dry-run      offline: the plan and the template names, no Daytona call
  (default)      Daytona: create, wait for start and end one sandbox per image
  --survey FILE  as the default, and each sandbox first runs ``SURVEY_PROBE``
                 (WP-v3-7): ``df`` of ``/`` (on Daytona the 10 GiB
                 writable disk, which the image's own files do not use:
                 MEASURED 2026-11-04, 24 KiB used in a fresh SWE-bench and
                 a Terminal-Bench sandbox), the image's own size (``du -sxk
                 /`` within 60 s, where ``timeout`` exists), the libc (glibc
                 version or musl), the tools the harness needs on Daytona (``sh``,
                 ``setsid``, ``tar``, ``stat``, ``sleep``, ``env``,
                 ``readlink``) and the ones d153 uses (``python3``, ``bash``,
                 ``timeout``, ``curl``, ``wget``, SWE-bench's
                 ``/opt/miniconda3/bin/python3.11``), the user, ``nproc``,
                 ``cpu.max`` (or the CFS quota), Python's CPU count and
                 affinity, ``memory.max``, the kernel, the OS release, and
                 the default environment of a root exec (``SHELL``, ``PS1``,
                 ``HOME`` and ``PATH`` values, ``DAYTONA_*`` names only, never
                 their values). One JSON line per image goes to FILE as it
                 ends (FILE must not exist); the report's ``survey`` holds
                 the summary: the 10 largest images and the 10 using the
                 most of the writable disk, images
                 missing a tool the harness needs, musl or glibc older than
                 2.28 (the Pi layer refuses those), and ``cpu.max`` beside
                 ``nproc``. The pass also fills the build cache; a second
                 pass shows the cached create seconds (``create_sec``).

``--split NAME`` (repeatable) limits the plan to a dataset of
``tests/assets/splits.json`` (``mini``, ``heldout``, ``full``), like
``--only`` for each of its ids.

The key is read only from the file named by ``D153_DAYTONA_KEY_FILE`` (or
``--key-file``); it is never printed. Run the live mode with the harness
venv (the ``daytona`` extra, ``daytona==0.227.0``) from a host that may
hold the key.

Exit status: 0 every image built; 1 a build failed or left a sandbox; 2
the plan is inconsistent; 3 pending or not public derived images.
"""

from __future__ import annotations

import argparse
import ast
import contextlib
import dataclasses
import json
import re
import secrets
import shlex
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import daytona_ops  # noqa: E402
from daytona_ledger import CLOSED_OUTCOMES, Ledger  # noqa: E402

TASK_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = TASK_ROOT.parent
IMAGES = TASK_ROOT / "tests" / "assets" / "images.json"
SPLITS = TASK_ROOT / "tests" / "assets" / "splits.json"
MANIFEST = TASK_ROOT / "images.manifest"
HARNESS_DAYTONA = daytona_ops.HARNESS_DAYTONA
PREFIX = "d153"
CPUS, MEMORY_MB, DISK_MB = 4, 8192, 10240
DEFAULT_CONCURRENCY = 4
MAX_CONCURRENCY = 16
PROBE_TIMEOUT_S = 120
HARNESS_TOOLS = ("sh", "setsid", "tar", "stat", "sleep", "env", "readlink")
D153_TOOLS = ("python3", "bash", "timeout", "curl", "wget")
SWE_PYTHON = "/opt/miniconda3/bin/python3.11"
MIN_GLIBC = (2, 28)
# POSIX sh only (an image may lack bash); one ``key=value`` line each. The
# DAYTONA_* variables are listed by name only: their values never leave.
SURVEY_PROBE = r"""
v() { printf '%s=%s\n' "$1" "$2"; }
v df "$(df -Pk / 2>/dev/null | tail -n 1)"
v glibc "$(getconf GNU_LIBC_VERSION 2>/dev/null)"
v ldd "$(ldd --version 2>&1 | head -n 1)"
v musl "$(ls /lib/ld-musl-* 2>/dev/null | head -n 1)"
missing=""
for t in sh setsid tar stat sleep env readlink python3 bash timeout curl wget; do
  command -v "$t" >/dev/null 2>&1 || missing="$missing $t"
done
v missing "$missing"
v swe_python "$(test -x /opt/miniconda3/bin/python3.11 && echo yes || echo no)"
v user "$(id -un 2>/dev/null)"
v nproc "$(nproc 2>/dev/null)"
v cpu_max "$(cat /sys/fs/cgroup/cpu.max 2>/dev/null)"
v cfs "$(cat /sys/fs/cgroup/cpu/cpu.cfs_quota_us 2>/dev/null) $(cat /sys/fs/cgroup/cpu/cpu.cfs_period_us 2>/dev/null)"
v py_cpus "$(python3 -c 'import os; print(os.cpu_count(), len(os.sched_getaffinity(0)))' 2>/dev/null)"
v memory_max "$(cat /sys/fs/cgroup/memory.max 2>/dev/null ||
  cat /sys/fs/cgroup/memory/memory.limit_in_bytes 2>/dev/null)"
v kernel "$(uname -r 2>/dev/null)"
v os "$(grep -E '^(ID|VERSION_ID)=' /etc/os-release 2>/dev/null | tr '\n' ' ')"
v env_shell "${SHELL-<unset>}"
v env_ps1 "${PS1-<unset>}"
v env_home "${HOME-<unset>}"
v env_path "${PATH-<unset>}"
v env_daytona "$(env | sed -n 's/^\(DAYTONA_[A-Za-z0-9_]*\)=.*/\1/p' | tr '\n' ' ')"
v done yes
command -v timeout >/dev/null 2>&1 && v image_kib "$(timeout 60 du -sxk / 2>/dev/null | cut -f1)"
"""
SURVEY_KEYS = ("df", "glibc", "ldd", "musl", "missing", "swe_python", "user", "nproc", "cpu_max", "cfs", "py_cpus",
               "memory_max", "kernel", "os", "env_shell", "env_ps1", "env_home", "env_path", "env_daytona", "done",
               "image_kib")
TTL_MINUTES = 60
CREATE_TIMEOUT_S = 1800.0
EXPECTED = {"swe": 500, "tb": 87, "derived": 2}


class PlanError(RuntimeError):
    pass


@dataclasses.dataclass
class Item:
    task: str
    kind: str
    ref: str | None
    template: str | None

    @property
    def pending(self) -> bool:
        return self.ref is None


def harness_functions(path: Path = HARNESS_DAYTONA) -> tuple[Callable, Callable, str]:
    """``sandbox_shape``, ``template_name`` and ``RECIPE`` executed from the
    harness files' own source (the modules import the SDK and the runtime,
    which an offline checkout may lack): the shape and recipe of the Daytona
    module, the name of the shared remote module beside it."""
    def pick(source: Path, defs: set, names: set) -> list:
        tree = ast.parse(source.read_text(), filename=str(source))
        body = [n for n in tree.body
                if (isinstance(n, ast.FunctionDef) and n.name in defs)
                or (isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id in names for t in n.targets))]
        found = {n.name for n in body if isinstance(n, ast.FunctionDef)} | {
            t.id for n in body if isinstance(n, ast.Assign) for t in n.targets if isinstance(t, ast.Name)}
        if found != defs | names:
            raise PlanError(f"{source}: missing {sorted((defs | names) - found)}")
        return body

    body = pick(path, {"sandbox_shape"}, {"RECIPE"})
    body += pick(path.with_name("sandbox_remote.py"), {"template_name"}, set())
    namespace: dict = {}
    exec("import hashlib, math\nfrom typing import Any, Sequence", namespace)
    exec(compile(ast.Module(body=body, type_ignores=[]), str(path), "exec"), namespace)
    return namespace["sandbox_shape"], namespace["template_name"], namespace["RECIPE"]


def load_plan(images: Path, manifest: Path | None, *, target: str = daytona_ops.DEFAULT_TARGET,
              prefix: str = PREFIX, only: list[str] | None = None, expected: dict | None = EXPECTED,
              functions: tuple | None = None) -> tuple[list[Item], tuple[int, int, int]]:
    shape_fn, name_fn, recipe = functions or harness_functions()
    shape = tuple(shape_fn(CPUS, MEMORY_MB, DISK_MB))
    if shape != (CPUS, MEMORY_MB // 1024, DISK_MB // 1024):
        raise PlanError(f"shape {CPUS} vCPU {MEMORY_MB} MiB {DISK_MB} MiB rounds to {shape}")
    daytona_ops.clamp_check(shape)
    pins = json.loads(images.read_text())
    kinds: dict[str, int] = {}
    for pin in pins.values():
        kinds[pin["kind"]] = kinds.get(pin["kind"], 0) + 1
    if expected is not None and kinds != expected:
        raise PlanError(f"{images}: kinds {kinds}, expected {expected}")
    items, names = [], {}
    for task, pin in pins.items():
        ref = pin.get("ref")
        if ref is None:
            if pin["kind"] != "derived":
                raise PlanError(f"{task}: no ref but kind {pin['kind']}")
            items.append(Item(task, pin["kind"], None, None))
            continue
        name = name_fn(prefix, ref, shape, f"{recipe}-{target}")
        if name in names:
            raise PlanError(f"{task} and {names[name]} share template {name}")
        names[name] = task
        items.append(Item(task, pin["kind"], ref, name))
    if manifest is not None:
        refs = [x.strip() for x in manifest.read_text().splitlines() if x.strip() and not x.startswith("#")]
        if refs != [item.ref for item in items if item.ref]:
            raise PlanError(f"{manifest}: refs differ from {images}")
    if only:
        unknown = sorted(set(only) - {item.task for item in items})
        if unknown:
            raise PlanError(f"unknown tasks {unknown}")
        items = [item for item in items if item.task in set(only)]
    return items, shape


def split_ids(names: list[str], splits: Path = SPLITS) -> list[str]:
    datasets = json.loads(splits.read_text())["datasets"]
    unknown = sorted(set(names) - set(datasets))
    if unknown:
        raise PlanError(f"{splits}: no dataset {', '.join(unknown)}")
    return list(dict.fromkeys(i for name in names for i in datasets[name]["ids"]))


def anonymously_readable(ref: str) -> bool:
    """True when the image manifest of ``ref`` reads without credentials
    (setup/qemu_derive.py's registry client); any failure counts as not
    readable, so no build starts."""
    import qemu_derive

    try:
        host, repository, reference = qemu_derive.parse_ref(ref)
        qemu_derive.Registry(host, timeout=60).manifest(repository, reference)
    except Exception:  # noqa: BLE001 (reported as not_public; nothing is built)
        return False
    return True


class Prewarm:
    """Build the plan's images through a client of the ``daytona_ops`` protocol."""

    def __init__(self, client, shape: tuple[int, int, int], *, ledger: Ledger | None = None,
                 concurrency: int = DEFAULT_CONCURRENCY, retries: int = 2, backoff: float = 30.0,
                 spacing: float = 5.0, ttl_minutes: int = TTL_MINUTES, create_timeout: float = CREATE_TIMEOUT_S,
                 public_check: Callable[[str], bool] | None = None, via_gate: str | None = None,
                 survey: bool = False, sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic, out: Callable[[str], None] = print):
        if not 1 <= concurrency <= MAX_CONCURRENCY:
            raise PlanError(f"concurrency must be 1..{MAX_CONCURRENCY}")
        daytona_ops.clamp_check(shape)
        self.client, self.shape, self.ledger = client, shape, ledger
        self.concurrency, self.retries, self.backoff, self.spacing = concurrency, retries, backoff, spacing
        self.ttl_minutes, self.create_timeout = ttl_minutes, create_timeout
        self.public_check = public_check
        if via_gate is not None and not re.fullmatch(r"[a-z0-9.-]+(?::[0-9]+)?", via_gate):
            raise PlanError(f"--via-gate {via_gate!r} is not a host name")
        self.via_gate = via_gate
        self.survey = survey
        self.sleep, self.clock, self.out = sleep, clock, out
        self._lock = threading.Lock()
        self._building: set[str] = set()
        self._last_start: float | None = None

    def _space(self) -> None:
        with self._lock:
            now = self.clock()
            wait = 0.0 if self._last_start is None else self._last_start + self.spacing - now
            self._last_start = now + max(0.0, wait)
        if wait > 0:
            self.sleep(wait)

    def one(self, item: Item) -> dict:
        result = {"task": item.task, "kind": item.kind, "ref": item.ref, "template": item.template}
        if item.pending:
            return dict(result, status="pending")
        if item.kind == "derived" and self.public_check is not None and not self.public_check(item.ref):
            return dict(result, status="not_public", builds=0)
        with self._lock:
            if item.template in self._building:
                raise PlanError(f"two concurrent builds of {item.template}")
            self._building.add(item.template)
        builds, error, outcome, probe, create_sec = 0, None, None, None, None
        started = self.clock()
        try:
            while builds <= self.retries:
                self._space()
                builds += 1
                name = f"{item.template}-pw-{secrets.token_hex(4)}"
                labels = {"d153_tool": "prewarm", "d153_template": item.template}
                image = item.ref if self.via_gate is None else f"{self.via_gate}/{item.ref}"
                self.out(f"build {item.template} {item.task} attempt {builds}")
                began = self.clock()
                try:
                    box = daytona_ops.create_tracked(
                        self.client, self.ledger, name=name, image=image, shape=self.shape, labels=labels,
                        ttl_minutes=self.ttl_minutes, timeout=self.create_timeout, source="daytona_prewarm",
                        sleep=self.sleep)
                except Exception as failure:  # noqa: BLE001 (retried, then reported)
                    error = failure
                    self.sleep(self.backoff * builds)
                    continue
                create_sec = round(self.clock() - began, 1)
                try:
                    if self.survey:
                        probe = survey_probe(self.client, box.id)
                finally:
                    outcome = daytona_ops.cleanup(self.client, box, self.ledger, sleep=self.sleep,
                                                  settle_timeout=self.create_timeout)
                error = None
                break
        finally:
            with self._lock:
                self._building.discard(item.template)
        seconds = round(self.clock() - started, 1)
        if error is not None:
            return dict(result, status="failed", builds=builds, seconds=seconds, error=str(error)[:500])
        extra = {"create_sec": create_sec} | ({"probe": probe} if self.survey else {})
        if outcome not in CLOSED_OUTCOMES:
            return dict(result, status="left", builds=builds, seconds=seconds, cleanup=outcome, **extra)
        return dict(result, status="built", builds=builds, seconds=seconds, cleanup=outcome, **extra)

    def run(self, items: list[Item], sink: Callable[[dict], None] | None = None) -> list[dict]:
        seen = set()
        for item in items:
            if item.template and item.template in seen:
                raise PlanError(f"template {item.template} appears twice in the plan")
            seen.add(item.template)
        results: list[dict] = []
        with ThreadPoolExecutor(max_workers=self.concurrency) as pool:
            for result in pool.map(self.one, items):
                results.append(result)
                if sink is not None:
                    sink(result)
                self.out(json.dumps(result, sort_keys=True))
                sys.stdout.flush()
        return results


def parse_probe(output: str) -> dict:
    """The ``key=value`` lines of ``SURVEY_PROBE``, with the measures derived from them."""
    raw = {}
    for line in output.splitlines():
        key, sep, value = line.partition("=")
        if sep and key in SURVEY_KEYS and key not in raw:
            raw[key] = value.strip()
    probe: dict = {"raw": raw, "complete": raw.get("done") == "yes"}
    fields = raw.get("df", "").split()
    try:
        probe["df_total_bytes"], probe["df_used_bytes"], probe["df_avail_bytes"] = (
            int(x) * 1024 for x in fields[1:4])
    except (ValueError, IndexError):
        probe["df_total_bytes"] = probe["df_used_bytes"] = probe["df_avail_bytes"] = None
    try:
        probe["image_bytes"] = int(raw.get("image_kib", "")) * 1024
    except ValueError:
        probe["image_bytes"] = None
    glibc = re.search(r"(\d+)\.(\d+)", raw.get("glibc", "")) or (
        re.search(r"(?:GLIBC|GNU libc)\D*(\d+)\.(\d+)", raw.get("ldd", ""), re.IGNORECASE))
    if raw.get("musl") or "musl" in raw.get("ldd", "").lower():
        probe["libc"] = "musl"
    elif glibc:
        probe["libc"] = f"glibc {glibc.group(1)}.{glibc.group(2)}"
    else:
        probe["libc"] = None
    missing = raw.get("missing", "").split()
    probe["missing_harness_tools"] = [t for t in HARNESS_TOOLS if t in missing]
    probe["missing_d153_tools"] = [t for t in D153_TOOLS if t in missing]
    probe["swe_python"] = raw.get("swe_python") == "yes"
    probe["daytona_env_names"] = raw.get("env_daytona", "").split()
    return probe


def survey_probe(client, sandbox_id: str, *, timeout: int = PROBE_TIMEOUT_S) -> dict:
    """``SURVEY_PROBE`` in one sandbox: the parsed probe, or the error (the sandbox is ended either way)."""
    try:
        code, output = client.exec(sandbox_id, "sh -c " + shlex.quote(SURVEY_PROBE), timeout=timeout)
    except Exception as error:  # noqa: BLE001 (recorded in the row; the cleanup still runs)
        return {"error": str(error)[:300], "complete": False}
    return {"exit_code": code} | parse_probe(output)


def libc_below(libc: str | None, floor: tuple[int, int] = MIN_GLIBC) -> bool:
    if not libc or libc == "musl":
        return True
    major, minor = (int(x) for x in libc.split()[1].split("."))
    return (major, minor) < floor


def survey_summary(results: list[dict]) -> dict:
    """What the survey answers (see the module): every row's probe complete, and the findings."""
    rows = [r for r in results if r.get("ref")]
    probes = {r["task"]: r.get("probe") or {} for r in rows}
    incomplete = sorted(t for t, p in probes.items() if not p.get("complete"))
    by_used = sorted(((p["df_used_bytes"], t) for t, p in probes.items() if p.get("df_used_bytes") is not None),
                     reverse=True)
    by_image = sorted(((p["image_bytes"], t) for t, p in probes.items() if p.get("image_bytes") is not None),
                      reverse=True)
    cpu: dict[str, int] = {}
    for p in probes.values():
        if p.get("complete"):
            raw = p["raw"]
            key = f"cpu.max {raw.get('cpu_max') or '-'}; cfs {raw.get('cfs') or '-'}; nproc {raw.get('nproc')}"
            cpu[key] = cpu.get(key, 0) + 1
    env: dict[str, int] = {}
    for p in probes.values():
        if p.get("complete"):
            raw = p["raw"]
            key = json.dumps({k: raw.get(k) for k in ("env_shell", "env_ps1", "env_home", "env_daytona")},
                             sort_keys=True)
            env[key] = env.get(key, 0) + 1
    return {
        "images": len(rows),
        "built": sum(1 for r in rows if r.get("status") == "built"),
        "incomplete": incomplete,
        "largest_used": [{"task": t, "df_used_bytes": used, "df_avail_bytes": probes[t].get("df_avail_bytes")}
                         for used, t in by_used[:10]],
        "largest_image": [{"task": t, "image_bytes": size, "df_avail_bytes": probes[t].get("df_avail_bytes")}
                          for size, t in by_image[:10]],
        "missing_harness_tools": {t: p["missing_harness_tools"] for t, p in sorted(probes.items())
                                  if p.get("missing_harness_tools")},
        "missing_d153_tools": {t: p["missing_d153_tools"] for t, p in sorted(probes.items())
                               if p.get("missing_d153_tools")},
        "musl_or_old_glibc": {t: p.get("libc") for t, p in sorted(probes.items())
                              if p.get("complete") and libc_below(p.get("libc"))},
        "cpu": dict(sorted(cpu.items())),
        "default_env": dict(sorted(env.items())),
        "create_sec": sorted(r["create_sec"] for r in rows if r.get("create_sec") is not None),
        "ok": bool(rows) and not incomplete and all(r.get("status") == "built" for r in rows),
    }


def summary(results: list[dict]) -> dict:
    counts: dict[str, int] = {}
    for result in results:
        counts[result["status"]] = counts.get(result["status"], 0) + 1
    return counts


def exit_status(counts: dict, allow_pending: bool) -> int:
    if counts.get("failed") or counts.get("left"):
        return 1
    if (counts.get("pending") or counts.get("not_public")) and not allow_pending:
        return 3
    return 0


@contextlib.contextmanager
def host_lock(path: Path):
    import fcntl

    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise PlanError(f"another prewarm holds {path}") from None
        yield


def main(argv: list[str] | None = None, client=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--images", type=Path, default=IMAGES)
    parser.add_argument("--manifest", type=Path, default=MANIFEST)
    parser.add_argument("--prefix", default=PREFIX)
    parser.add_argument("--target", default=daytona_ops.DEFAULT_TARGET)
    parser.add_argument("--api-url")
    parser.add_argument("--key-file")
    parser.add_argument("--ledger", type=Path, help="default: D153_DAYTONA_LEDGER or ~/.cache/d153/daytona-ledger.jsonl")
    parser.add_argument("--only", action="append", help="task name; repeat for several")
    parser.add_argument("--split", action="append", help="a dataset of splits.json; repeat for several")
    parser.add_argument("--splits", type=Path, default=SPLITS, help=argparse.SUPPRESS)
    parser.add_argument("--limit", type=int, help="at most this many images (in images.json order)")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--concurrency", type=int, default=DEFAULT_CONCURRENCY,
                        help=f"builds at once, 1 to {MAX_CONCURRENCY} (keep it under the quota's live sandboxes)")
    parser.add_argument("--retries", type=int, default=2)
    parser.add_argument("--backoff", type=float, default=30.0)
    parser.add_argument("--spacing", type=float, default=5.0, help="seconds between build starts")
    parser.add_argument("--allow-pending", action="store_true")
    parser.add_argument("--via-gate", help="warm <HOST>/<ref>, the names Work pulls through the image gate")
    parser.add_argument("--report", type=Path, help="write the results as JSON here")
    parser.add_argument("--survey", type=Path, help="probe each sandbox and write one JSON line per image here")
    parser.add_argument("--lock", type=Path, default=Path(tempfile.gettempdir()) / "d153-daytona-prewarm.lock")
    args = parser.parse_args(argv)
    try:
        only = list(args.only or []) + (split_ids(args.split, args.splits) if args.split else [])
        items, shape = load_plan(args.images, args.manifest, target=args.target, prefix=args.prefix,
                                 only=only or None)
        if args.limit is not None:
            items = items[: args.limit]
        if args.survey is not None and args.dry_run:
            raise PlanError("--survey runs the probe in Daytona: not with --dry-run")
        if args.survey is not None and args.survey.exists():
            raise PlanError(f"{args.survey} exists: a survey writes a new file")
        if args.dry_run:
            results = [{"task": i.task, "kind": i.kind, "ref": i.ref, "template": i.template,
                        "status": "pending" if i.pending else "planned"} for i in items]
            for result in results:
                print(json.dumps(result, sort_keys=True))
        else:
            ledger = Ledger(args.ledger) if args.ledger else Ledger.from_env()
            if ledger is None:
                raise PlanError("the ledger is off: a key that cannot list needs it to find its sandboxes")
            if client is None:
                client = daytona_ops.real_ops(args.key_file, args.target, args.api_url)
            with host_lock(args.lock), contextlib.ExitStack() as stack:
                runner = Prewarm(client, shape, ledger=ledger, concurrency=args.concurrency, retries=args.retries,
                                 backoff=args.backoff, spacing=args.spacing, public_check=anonymously_readable,
                                 via_gate=args.via_gate, survey=args.survey is not None)
                sink = None
                if args.survey is not None:
                    rows = stack.enter_context(args.survey.open("x"))

                    def sink(result: dict) -> None:
                        rows.write(json.dumps(result, sort_keys=True) + "\n")
                        rows.flush()
                results = runner.run(items, sink=sink)
    except (PlanError, daytona_ops.OpsError) as error:
        print(f"daytona_prewarm: {error}", file=sys.stderr)
        return 2
    counts = summary(results)
    mode = "dry-run" if args.dry_run else "build"
    report = {"mode": mode, "prefix": args.prefix, "target": args.target, "shape": list(shape),
              "images": len([r for r in results if r["ref"]]), "counts": counts, "results": results}
    if args.survey is not None:
        report["survey"] = survey_summary(results)
        report["ok"] = report["survey"]["ok"] and exit_status(counts, args.allow_pending) == 0
    if args.report:
        args.report.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
    print(json.dumps({"mode": mode, "counts": counts}
                     | ({"survey_ok": report["survey"]["ok"]} if args.survey is not None else {}), sort_keys=True))
    if args.dry_run:
        return 3 if counts.get("pending") and not args.allow_pending else 0
    status = exit_status(counts, args.allow_pending)
    if status == 0 and args.survey is not None and not report["survey"]["ok"]:
        return 1
    return status


if __name__ == "__main__":
    sys.exit(main())
