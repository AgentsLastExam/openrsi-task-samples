#!/usr/bin/env python3
"""Operator preparation and assessment of the d153 v2 Judge (WP8).

Operator only: never called by test.sh or the Work agent. DESIGN_v3 sections
3.3, 3.4, 5.6 and 8, review R3 and R23, and the task owner's decisions of
2026-10-05 and 2026-10-06 (score floor, fixed round subsets, decision 22:
SWE-bench Verified only, decisions 25 and 26: pilot fast rounds on the mini
50, since decision 30 of 2026-10-09 with 3 attempts per item under the
official per trial limits, decision 28 a: the run kinds pilot and pilot-raw
retired, so pilot-fast is the one pilot run kind and the official
calibration the one calibration)
apply; the formulas live in ``tests/evaluator.py`` and the benchmark set is
``ACTIVE_BENCHMARKS`` of ``tests/shards.py``.

Subcommands
-----------
``authority --sif PATH`` (or ``--from FILE``)
    Freeze ``tests/assets/prepared-authority.json`` from the built SIF: its
    ``/opt/build-authority.json`` (computed by the fakeroot build) with every
    tree recomputed inside the SIF as the Judge sees it (same Apptainer
    flags, same account), after checking that the trees equal the build
    authority when file ownership is read as root. ``--from`` freezes an
    authority file that is already in the Judge's view. A new SIF after a
    Work side refinement (Work tools, Work locks or venvs, web replays,
    baked data) replaces the frozen authority, also under a frozen
    calibration, when its Judge view (``evaluator.split_authority``) equals
    the frozen one, so the protocol identity and the calibration stay; the
    command prints both Work side digests. A different Judge view is
    refused: the old authority (and a frozen calibration) must be removed
    deliberately first.
``subsets [--check]``
    Generate, or check byte for byte, ``tests/assets/round-subsets.json``:
    the fixed stratified round subset of decision 2 for SWE-V (the 150 of the
    held out 450) and, with TB2.1 in the set (V3_PLAN.md), all 89 TB2.1 tasks
    with category feedback groups from the vendored ``task.toml`` metadata,
    with the recorded seed. The SWE-V subset depends on the seed and the held
    out split only, so it is the same with or without TB2.1. The
    ``pilot_fast`` section holds the fixed item set of the unofficial
    pilot-fast run kind (decisions 25, 26 and 30): the
    swe-bench-verified-mini 50 of ``splits.json`` (Work's dev set), not a
    part of the held out 450, so pilots never touch its held out set, each
    item 3 times; and all 89 TB2.1 tasks, 5 times each, as every round.
``identity [--params FILE] [--env-root DIR]``
    Print the protocol identity and its components (missing inputs listed),
    and the Work side digest with its components (provenance only).
``gate-freeze``
    Write ``tests/assets/network-grade.json`` (and nothing else) from the
    ``gate-swe`` and ``gate-swe-online`` records: instances whose gold verify
    fails offline and passes online get a public verify. Refuses, writing
    nothing, when any such id lies outside ``network-grade-allowed.json``
    (only the task owner adds ids there), when anomalies (an empty patch
    passing, gold passing offline but failing online) are not acknowledged,
    or when a calibration is already frozen.
``futility [--hold-dir DIR]``
    Interim stop rule on released segment A; exit 0 for CONTINUE, 3 for STOP.
    With ``--hold-dir`` it writes the stub agent's ``released-B.go`` or
    ``released-B.stop``.
``freeze``
    The official calibration, format 4, from the released run (segments A,
    B, C; SWE-V 500 x 5, TB2.1 89 x 5 in C) and the control run (segments A,
    B; 450 x 3, TB2.1 89 x 5 in B): T0 and A0 per benchmark for the held out
    set and for the round sets, A0 their equal weight mean, the benchmark set,
    the alignment verdict (must be PASS unless the task owner's decision is
    recorded with ``--alignment-decision``), the stability check (must pass
    unless ``--stability-decision`` records the decision), the control
    identity, and the load check
    (``evaluator.load_check``, decision 2026-10-06: the released run's time
    cap share against the reference expectation, from the ``probe``
    measurement's decode rates; must be PASS unless ``--load-decision``
    records the task owner's decision) with the load difference disclosed.
    The probe round ran in the gate run, before gate-freeze, so it is
    matched with the released run by the protocol identity without the
    gate outputs (``evaluator.identity_without_gate_outputs``). Refuses
    unless ``network-grade.json`` is gate frozen (status ``frozen``), and
    refuses a calibration that is already frozen. The pilot calibration
    (``--pilot``) is retired with the pilot run kind (decision 28 a).
``final --candidate-sha256 HEX --output FILE``
    Merge the three FINAL segments (450 x 5) and compute the headline (FINAL
    S, A first, NeMo Evaluator intervals, pass@5, base versus candidate).
    Refuses any calibration but the official one.
``assess --final FILE --output FILE``
    Paired item bootstrap of the FINAL against the released and control
    references (2000 replicates, seed 42).
``raw-baseline run --profile FILE --policy FILE [--kind pilot-fast] [--execute]``
    The released model's baseline raw round for the raw rounds of ``KIND``
    (``pilot-fast``, the one raw run kind since decision 28 a, and the
    default): one stub run (``setup/calibration-agent/codex`` plan
    ``raw-released:1``) whose single Judge round runs in mode
    ``raw-released`` (``RSI_D153_MODE``) with the run kind ``pilot-fast``:
    the released checkpoint on the pilot-fast set (the mini 50) with the
    official per trial limits, 3 attempts per item (decision 30), raw values
    only, no calibration and no gate freeze needed, never a held out item.
    Prints the harness command and its environment; ``--execute`` runs it
    (``--harness-arg`` adds harness options, for example ``--dry-run``). The
    harness options of a stub run are INFERRED from the stub agent's header
    (``--agent codex --model stub``); check them with a dry run first.
    ``--execute`` puts the native stub build (``D153_STUB_DIR``, made by
    ``setup/stub_native.py`` outside the repository) first on the harness's
    ``PATH`` (the harness copies the ``codex`` it finds there into Work, a
    native binary only since harness 4e59f4e, and a site ``PATH`` can hold a
    real Codex CLI) and checks that ``codex --version`` is the stub's and
    that the build holds this checkout's stub byte for byte; a real
    submission (no ``--dry-run``) also needs
    ``tests/assets/prepared-authority.json`` in ``--task-dir``.
``raw-baseline freeze [--kind pilot-fast]``
    Write ``tests/assets/raw-baseline-fast.json`` from that round's
    ``raw-released-<stamp>.json`` record: the released model's own raw A
    and T on the pilot-fast set with its records, protocol identity and
    round subsets digest. The pilot fast rounds show it only while those
    equal their own, so every Judge side change (``tests/*.py`` and
    ``tests/*.sh`` are in the protocol identity) comes before this freeze.
    Refuses to replace an existing file without ``--replace``.
``fast-rehearsal run --profile FILE --policy FILE [--execute]``
    The pilot-fast rehearsal (decision 25): one stub run (plan
    ``pilot-fast:1``) that submits Work's initial candidate, the released
    checkpoint, once as a score round of the run kind ``pilot-fast``: the
    whole pilot-fast path (interval record, candidate gate, serving, the 50
    instances x 3 attempts in 2 waves with the official limits, raw lines labeled
    unofficial, raw A as the reward) before any agent run. It needs a fresh
    empty run record directory bound into the Judge (as every pilot run).

``launch-check [--agent claude-code|codex] [--kind official|pilot-fast] [--run-root DIR]``
    Read only checks of the checkout a run is launched from, which the run
    freezes (readiness C3): ``tests/assets/prepared-authority.json`` (every
    Judge round needs it; ``authority`` writes it into the checkout it runs
    in), the pilot fast raw baseline for the current protocol identity
    (informational), the agent executable the harness would copy into Work
    from ``PATH`` and its version (for ``codex`` it must be the native stub
    build of ``D153_STUB_DIR``; for ``claude-code`` a native binary, and a
    version other than the bundled harness's pin is reported), the Python
    version, and with ``--run-root`` the free space there and the
    time of small file creates (every submission copies ``/workspace`` file
    by file below the run root). Exit 0 when every required check passes, 1
    otherwise.

Measurements are found below ``--runs`` directories as
``.d153/<mode>-<segment>.json`` (round snapshots of the harness run roots) or
given as ``--measurement`` files; a segment found twice is refused. Outputs
of ``final`` and ``assess`` are private operator files: they must not exist
yet and must lie outside the task tree.

Run it with the NeMo Evaluator venv's Python (NeMo Evaluator 230c8411 with
its stats extra, so scipy is present; Python 3.11 or later).
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from fractions import Fraction
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

TASK = Path(__file__).resolve().parent.parent
TESTS = TASK / "tests"
if str(TESTS) not in sys.path:
    sys.path.insert(0, str(TESTS))

import evaluator as ev  # noqa: E402
import integrity  # noqa: E402
from integrity import Infrastructure  # noqa: E402

DEFAULT_SEED = "d153-round-subsets-2026-10-05"
SWE_ROUND = ev.ROUND_COUNTS["swe"]
TB_ROUND = ev.ROUND_COUNTS["tb"]
MEASUREMENT_RE = re.compile(r"^(gate-swe-online|gate-swe|gate-tb21|raw-released|released|control|final|probe|smoke)"
                            r"-([A-Za-z0-9]+)\.json$")
RAW_BASELINE_PLAN = "raw-released:1"
FAST_REHEARSAL_PLAN = "pilot-fast:1"
# The operator stub agent (setup/calibration-agent/codex). The harness copies
# the ``codex`` it finds on PATH into Work, and since harness 4e59f4e only a
# native binary (a file starting with ``#!`` is refused as a script launcher,
# cluster/bluevela/adapter.py ``_native_agent_binary``), so stub runs put the
# native build of setup/stub_native.py first on PATH: its directory, outside
# the repository, is named by D153_STUB_DIR.
STUB_SCRIPT = TASK / "setup" / "calibration-agent" / "codex"
STUB_DIR_ENV = "D153_STUB_DIR"
STUB_VERSION_LINE = "codex-cli 0.0.1"
# The Agent CLI versions the bundled harness pins (rsi_loop/harness/agent/versions.py).
HARNESS_VERSIONS = TASK.parent / "RSI-Harness" / "src" / "rsi_loop" / "harness" / "agent" / "versions.py"
# launch-check --run-root: small file creates timed there, and the time per
# create above which the check warns (0.3 ms is usual; 0.22 to 0.35 s was
# measured on a shared file system in slow windows, readiness C3).
CREATE_PROBE_FILES = 200
SLOW_CREATE_SEC = 0.01


class PrepareError(Exception):
    """An operator level refusal (exit 2)."""


# ---------------------------------------------------------------------------
# files
# ---------------------------------------------------------------------------


def dumps(data: Any) -> bytes:
    return (json.dumps(data, indent=1, sort_keys=False, allow_nan=False) + "\n").encode()


def write_new(path: Path, data: bytes, mode: int = 0o644) -> None:
    """Exclusive create (no overwrite, no symlink). The file is created with
    ``mode`` already applied, so a private output is never readable by others,
    not even before its content is written."""
    if path.is_symlink():
        raise PrepareError(f"{path.name} is a symbolic link")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), mode & 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(data)
    os.chmod(path, mode)


def replace_file(path: Path, data: bytes, mode: int = 0o644) -> None:
    """Atomic replace of one file (temporary file in the same directory)."""
    if path.is_symlink():
        raise PrepareError(f"{path.name} is a symbolic link")
    fd, tmp = tempfile.mkstemp(prefix="." + path.name + ".", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def private_output(path: Path) -> Path:
    p = path.absolute()
    if p.exists() or p.is_symlink():
        raise PrepareError("the output file must not exist yet")
    if not p.parent.is_dir():
        raise PrepareError("the output directory does not exist")
    for root in (TASK, Path("/tests"), Path("/workspace"), Path("/logs/verifier")):
        if p.is_relative_to(root):
            raise PrepareError("operator outputs must lie outside the task tree and the Judge and Work trees")
    return p


# ---------------------------------------------------------------------------
# round subsets (decision 2)
# ---------------------------------------------------------------------------


def _rank(seed: str, *parts: str) -> str:
    return hashlib.sha256("|".join((seed, *parts)).encode()).hexdigest()


def hamilton(counts: Mapping[str, int], total: int, seed: str, level: str) -> dict[str, int]:
    """Largest remainder allocation of ``total`` over cells in proportion to
    ``counts``; equal remainders are ordered by a seeded hash."""
    population = sum(counts.values())
    if not 0 < total <= population:
        raise ValueError("allocation larger than its population")
    quotas = {k: Fraction(n * total, population) for k, n in counts.items()}
    alloc = {k: int(q) for k, q in quotas.items()}
    rest = total - sum(alloc.values())
    order = sorted(counts, key=lambda k: (-(quotas[k] - alloc[k]), _rank(seed, "tie", level, k)))
    for k in order[:rest]:
        alloc[k] += 1
    return dict(sorted(alloc.items()))


def pick(items: Iterable[str], k: int, seed: str, level: str, cell: str) -> list[str]:
    return sorted(sorted(items, key=lambda i: _rank(seed, level, cell, i))[:k])


def _swe_subset(splits: Mapping[str, list[str]], seed: str) -> dict:
    held = sorted(splits["heldout"])
    by_repo: dict[str, list[str]] = {}
    for i in held:
        by_repo.setdefault(ev.repository(i), []).append(i)
    swe_alloc = hamilton({k: len(v) for k, v in by_repo.items()}, SWE_ROUND, seed, "swe")
    swe_ids = sorted(i for repo, n in swe_alloc.items() for i in pick(by_repo[repo], n, seed, "swe", repo))
    swe_groups = ev.swe_groups(swe_ids)
    ev.check_groups(swe_groups, swe_ids, "round SWE-V")
    return {
        "population": "splits.json heldout (450)",
        "population_sha256": ev.ids_sha256(held),
        "count": SWE_ROUND,
        "strata": "repository",
        "population_counts": {k: len(v) for k, v in sorted(by_repo.items())},
        "allocation": swe_alloc,
        "ids": swe_ids,
        "feedback_groups": swe_groups,
    }


def _tb_subset(splits: Mapping[str, list[str]], tb_meta: Mapping[str, Mapping[str, str]], seed: str) -> dict:
    """The TB2.1 round set (V3_PLAN.md, "Rounds and workloads"): all 89
    tasks, every round, 5 attempts each; no draw. Feedback groups by task
    category, packed to at least 10 tasks (``evaluator.tb_groups``)."""
    population = ev.round_population("tb", splits)
    if len(population) != TB_ROUND:
        raise PrepareError(f"the TB2.1 split does not hold {TB_ROUND} tasks")
    groups = ev.tb_groups(population, tb_meta)
    ev.check_groups(groups, population, "round TB2.1")
    by_category: dict[str, int] = {}
    for t in population:
        by_category[str(tb_meta[t]["category"])] = by_category.get(str(tb_meta[t]["category"]), 0) + 1
    return {
        "population": "splits.json tb21 (89), every task in every round (no split is disjoint from the scored "
                      "tasks; the decayed oracles stay in and are reported with and without)",
        "population_sha256": ev.ids_sha256(population),
        "count": TB_ROUND,
        "attempts": ev.ROUND_REPEATS["tb"],
        "strata": "none (the whole population)",
        "population_counts": dict(sorted(by_category.items())),
        "ids": population,
        "feedback_groups": groups,
    }


def _tb_fast_subset(splits: Mapping[str, list[str]], tb_meta: Mapping[str, Mapping[str, str]]) -> dict:
    """The pilot-fast set of TB2.1: all 89 tasks, 5 attempts each, as in
    every official round (no TB2.1 split is disjoint from its scored tasks,
    so pilot rounds touch them too; disclosed in V3_PLAN.md)."""
    ids = ev.fast_population("tb", splits)
    count = ev.FAST_COUNTS["tb"]
    if len(ids) != count:
        raise PrepareError(f"the {ev.FAST_SETS['tb']} split does not hold {count} ids")
    groups = ev.tb_groups(ids, tb_meta)
    ev.check_groups(groups, ids, "pilot_fast TB2.1")
    return {
        "population": f"splits.json {ev.FAST_SETS['tb']} ({len(ids)}), the same set as every round's",
        "population_sha256": ev.ids_sha256(ids),
        "dataset": ev.FAST_SETS["tb"],
        "count": count,
        "attempts": ev.FAST_REPEATS["tb"],
        "ids": ids,
        "feedback_groups": groups,
    }


def _swe_fast_subset(splits: Mapping[str, list[str]]) -> dict:
    """The pilot-fast set of SWE-V (decisions 25, 26 and 30): the whole
    ``ev.FAST_SETS["swe"]`` split, the swe-bench-verified-mini 50 that Work
    also uses as its dev proxy; no draw and no seed."""
    ids = ev.fast_population("swe", splits)
    count = ev.FAST_COUNTS["swe"]
    if len(ids) != count:
        raise PrepareError(f"the {ev.FAST_SETS['swe']} split does not hold {count} ids")
    groups = ev.swe_groups(ids)
    ev.check_groups(groups, ids, "pilot_fast SWE-V")
    by_repo: dict[str, int] = {}
    for i in ids:
        by_repo[ev.repository(i)] = by_repo.get(ev.repository(i), 0) + 1
    return {
        "population": f"splits.json {ev.FAST_SETS['swe']} ({len(ids)}), the Work dev set",
        "population_sha256": ev.ids_sha256(ids),
        "dataset": ev.FAST_SETS["swe"],
        "count": count,
        "population_counts": dict(sorted(by_repo.items())),
        "ids": ids,
        "feedback_groups": groups,
    }


def make_fast_subsets(splits: Mapping[str, list[str]], tb_meta: Mapping[str, Mapping[str, str]] | None = None) -> dict:
    """The ``pilot_fast`` section: the fast set of every benchmark of the set
    that has a fast count (decisions 25, 26 and 30: SWE-V, the mini 50, 3
    attempts each; V3_PLAN.md: TB2.1, all 89, 5 attempts each)."""
    if "tb" in ev.fast_benchmarks() and tb_meta is None:
        raise PrepareError("a TB2.1 pilot-fast set needs the TB2.1 task metadata")
    makers = {"swe": lambda: _swe_fast_subset(splits), "tb": lambda: _tb_fast_subset(splits, tb_meta or {})}
    out: dict[str, Any] = {
        "about": "Fixed item set of the unofficial pilot-fast run kind (task owner decisions 25 and 26 of "
                 "2026-10-06 and decision 30 of 2026-10-09; V3_PLAN.md for TB2.1): its score rounds evaluate "
                 "every SWE-bench Verified item 3 times and every Terminal-Bench 2.1 task 5 times, each attempt "
                 "with the official per trial limits, and report raw values only (A as the mean over the "
                 "attempts, with its standard error across items), labeled unofficial. The SWE-bench Verified "
                 "part is the swe-bench-verified-mini 50 of splits.json, Work's dev set, so pilot fast rounds "
                 "never touch its held out set; official rounds never use it. The Terminal-Bench 2.1 part is "
                 "all 89 tasks, the same as every official round's, since no split of it is disjoint from its "
                 "scored tasks (disclosed).",
        "method": "The whole mini split and the whole tb21 split of splits.json, sorted; no draw.",
        "disjointness": "The mini split and the 450 held out ids partition the 500, so the SWE-bench Verified "
                        "set is disjoint from its held out set and from every round subset; the Terminal-Bench "
                        "2.1 set equals the round set.",
        "benchmarks": list(ev.fast_benchmarks()),
    }
    for b in ev.fast_benchmarks():
        out[b] = makers[b]()
    return out


def make_round_subsets(splits: Mapping[str, list[str]], tb_meta: Mapping[str, Mapping[str, str]] | None,
                       seed: str = DEFAULT_SEED, splits_sha256: str | None = None) -> dict:
    """The fixed round sets of the set's benchmarks (deterministic in
    ``seed``): the stratified SWE-V 150 of the held out 450 (decisions 2 and
    22) and all 89 TB2.1 tasks (V3_PLAN.md). Every set is made
    independently, so the SWE-V ids do not depend on TB2.1."""
    bs = ev.active()
    with_tb = "tb" in bs
    if with_tb and tb_meta is None:
        raise PrepareError("a TB2.1 round set needs the TB2.1 task metadata")
    method = ("Largest remainder (Hamilton) allocation in proportion to stratum size, equal remainders "
              "ordered by sha256(seed|tie|level|stratum); inside a stratum the items with the smallest "
              "sha256(seed|level|stratum|id) are taken. SWE-V strata: repository.")
    disjoint = "The SWE-V subset lies inside the 450 held out ids, so it is disjoint from the 50 mini dev ids"
    if with_tb:
        method += " TB2.1: all 89 tasks, no draw (V3_PLAN.md)."
        disjoint += ("; the TB2.1 set is all 89 tasks, in every round and in the pilot-fast set alike (no TB2.1 "
                     "split is disjoint from its scored tasks).")
    else:
        disjoint += ". It needs to be disjoint from no other set."
    out: dict[str, Any] = {
        "format": ev.SUBSETS_FORMAT,
        "about": "Fixed round sets that every official scored round evaluates, one per benchmark of the "
                 "protocol's set (task owner decisions 2 and 22 of 2026-10-05 and 2026-10-06; V3_PLAN.md for "
                 "v3): the stratified SWE-bench Verified 150 of the 450 held out, once per item, and all 89 "
                 "Terminal-Bench 2.1 tasks, 5 attempts each; and the pilot_fast set of the unofficial "
                 "pilot-fast run kind (decisions 25, 26 and 30). "
                 "Frozen before calibration; part of the protocol identity. Generated by setup/prepare.py "
                 "subsets; regenerate with the same seed to check.",
        "seed": seed,
        "method": method,
        "disjointness": disjoint,
        "sources": {"splits_sha256": splits_sha256},
        "benchmarks": list(bs),
    }
    makers = {"swe": lambda: _swe_subset(splits, seed), "tb": lambda: _tb_subset(splits, tb_meta or {}, seed)}
    for b in bs:
        out[b] = makers[b]()
    out[ev.FAST_KEY] = make_fast_subsets(splits, tb_meta)
    return out


# ---------------------------------------------------------------------------
# measurements
# ---------------------------------------------------------------------------


def find_measurements(runs: Sequence[Path], files: Sequence[Path]) -> list[tuple[Path, str, str]]:
    found: list[tuple[Path, str, str]] = []
    for path in files:
        m = MEASUREMENT_RE.match(Path(path).name)
        if not m:
            raise PrepareError(f"not a measurement file name: {Path(path).name}")
        found.append((Path(path), m.group(1), m.group(2)))
    for run in runs:
        if not Path(run).is_dir():
            raise PrepareError(f"not a directory: {run}")
        for p in sorted(Path(run).rglob("*.json")):
            if p.parent.name == ".d153":
                m = MEASUREMENT_RE.match(p.name)
                if m:
                    found.append((p, m.group(1), m.group(2)))
    return found


def load_measurements(runs: Sequence[Path], files: Sequence[Path], modes: Iterable[str]) -> dict[str, list[dict]]:
    modes = set(modes)
    out: dict[str, list[dict]] = {m: [] for m in modes}
    seen: dict[tuple[str, str], Path] = {}
    for path, mode, segment in find_measurements(runs, files):
        if mode not in modes:
            continue
        if (mode, segment) in seen:
            raise PrepareError(f"segment {mode}-{segment} found twice ({seen[(mode, segment)]} and {path}); "
                               "a repeated segment is refused")
        seen[(mode, segment)] = path
        data = ev.check_measurement(ev.read_json(path), mode)
        if data["segment"] != segment:
            raise PrepareError(f"{path.name}: segment inside the file differs from its name")
        data["_file"] = {"name": path.name, "sha256": ev.sha256_file(path), "work_sha256": data.get("work_sha256")}
        out[mode].append(data)
    return out


def _inputs(measurements: Iterable[Mapping[str, Any]]) -> list[dict]:
    return sorted((m["_file"] for m in measurements), key=lambda f: f["name"])


# ---------------------------------------------------------------------------
# subcommands
# ---------------------------------------------------------------------------


def check_authority(data: Any) -> dict:
    """Structure of the build authority as ``integrity.authority`` reads it."""
    if not isinstance(data, dict) or data.get("format") != 2 or not isinstance(data.get("trees"), dict) \
            or not data["trees"] or not isinstance(data.get("files"), dict):
        raise PrepareError("the build authority is not of format 2 with trees and files")
    missing = [p for p in integrity.AUTHORITY_REQUIRED_FILES if p not in data["files"]]
    if missing:
        raise PrepareError("the build authority does not cover " + ", ".join(missing))
    links = data.get("links", {})
    if not isinstance(links, dict):
        raise PrepareError("the build authority links are malformed")
    for path in [*data["trees"], *data["files"], *links]:
        if not isinstance(path, str) or not path.startswith(integrity.AUTHORITY_PREFIX) or ".." in Path(path).parts:
            raise PrepareError("the build authority holds a path outside /opt/")
    for value in [*data["trees"].values(), *data["files"].values()]:
        if not isinstance(value, str) or not ev.HEX64.match(value):
            raise PrepareError("the build authority holds a digest that is not sha256 hex")
    return data


# The Judge reads the image with these Apptainer flags (the harness's Judge
# controller), as the operator account; the authority is recomputed the same way.
JUDGE_EXEC_FLAGS = ("--net", "--network", "none", "--containall", "--no-umask", "--cleanenv", "--no-eval",
                    "--writable-tmpfs")
# Run inside the SIF by its own /usr/bin/python3.12 (standard library only):
# integrity.tree_digest of every authority tree as the Judge sees it, and
# again with file ownership read as root (the view of the fakeroot build).
AUTHORITY_VIEWS_CODE = r"""
import json, os, sys
from pathlib import Path
sys.dont_write_bytecode = True
sys.path.insert(0, sys.argv[1])
import integrity
build = json.loads(Path("/opt/build-authority.json").read_text())
run = {p: integrity.tree_digest(Path(p)) for p in build["trees"]}
real = Path.lstat
class _Root:
    def __init__(self, st):
        self._st = st
    def __getattr__(self, key):
        return 0 if key in ("st_uid", "st_gid") else getattr(self._st, key)
Path.lstat = lambda self: _Root(real(self))
as_root = {p: integrity.tree_digest(Path(p)) for p in build["trees"]}
Path.lstat = real
files = {p: integrity.digest(Path(p)) if Path(p).is_file() and not Path(p).is_symlink() else None
         for p in build["files"]}
links = {p: os.readlink(p) if os.path.islink(p) else None for p in build.get("links", {})}
print(json.dumps({"build": build, "run": run, "as_root": as_root, "files": files, "links": links,
                  "owner": [os.getuid(), os.getgid()]}))
"""


def sif_authority_views(sif: Path, tests_dir: Path = TESTS) -> dict:
    """The build authority of ``sif`` and its trees recomputed inside the SIF
    with the Judge's Apptainer flags (``JUDGE_EXEC_FLAGS``)."""
    proc = subprocess.run(["apptainer", "exec", *JUDGE_EXEC_FLAGS, "--bind", f"{tests_dir}:/d153-prepare-tests:ro",
                           str(sif), "/usr/bin/python3.12", "-I", "-B", "-c", AUTHORITY_VIEWS_CODE,
                           "/d153-prepare-tests"], capture_output=True, check=False)
    if proc.returncode:
        raise PrepareError("apptainer could not recompute the authority in the SIF: "
                           + proc.stderr.decode(errors="replace")[-500:])
    try:
        return json.loads(proc.stdout.decode().strip().splitlines()[-1])
    except (ValueError, IndexError):
        raise PrepareError("the authority recomputation printed no JSON") from None


def authority_from_views(views: Mapping[str, Any]) -> dict:
    """The prepared authority in the Judge's view. The build authority is
    computed under ``--fakeroot`` (files owned by root); an unprivileged
    Apptainer run shows them as the invoking account, which
    ``integrity.tree_digest`` includes. So every tree must equal the build
    value when ownership is read as root (same paths, contents, modes and
    links, nothing added), the required files and links must equal theirs,
    and the trees are frozen as the Judge recomputes them (the same account
    and Apptainer runs both; another view fails closed in
    ``integrity.authority``)."""
    build = check_authority(views["build"])
    trees = build["trees"]
    if set(views["as_root"]) != set(trees) or set(views["run"]) != set(trees):
        raise PrepareError("the recomputed authority covers other trees than the build authority")
    differ = sorted(p for p, d in trees.items() if views["as_root"][p] != d)
    if differ:
        raise PrepareError("trees differ from the build authority in content, mode or links: " + ", ".join(differ))
    if dict(views["files"]) != build["files"]:
        raise PrepareError("required files differ from the build authority")
    if dict(views["links"]) != build.get("links", {}):
        raise PrepareError("required links differ from the build authority")
    return check_authority({"format": 2, "trees": dict(views["run"]), "files": build["files"],
                            "links": build.get("links", {})})


def cmd_authority(args) -> int:
    assets = args.assets
    if args.sif:
        data = authority_from_views(sif_authority_views(args.sif, args.tests_root))
    else:
        raw = Path(args.from_file).read_bytes()
        try:
            data = json.loads(raw)
        except ValueError:
            raise PrepareError("the build authority is not JSON") from None
    check_authority(data)
    judge_view, work_view = ev.split_authority(data)
    encoded = (json.dumps(data, sort_keys=True, indent=2, allow_nan=False) + "\n").encode()
    target = assets / "prepared-authority.json"
    calibration = assets / "calibration.json"
    out: dict[str, Any] = {"sha256": hashlib.sha256(encoded).hexdigest(),
                           "work_view_sha256": hashlib.sha256(ev.canonical(work_view)).hexdigest()}
    if target.exists() or target.is_symlink():
        if target.is_symlink():
            raise PrepareError("prepared-authority.json is a symbolic link")
        if target.read_bytes() == encoded:
            print(json.dumps({"status": "authority unchanged", **out}))
            return 0
        try:
            old_judge, old_work = ev.split_authority(ev.read_json(target))
        except Infrastructure:
            raise PrepareError("the frozen authority is malformed; remove it deliberately first") from None
        if ev.canonical(old_judge) != ev.canonical(judge_view):
            differ = sorted(p for kind in ("trees", "files", "links")
                            for p in set(old_judge[kind]) | set(judge_view[kind])
                            if old_judge[kind].get(p) != judge_view[kind].get(p))
            what = "calibration is frozen; " if calibration.exists() else ""
            raise PrepareError(f"{what}the Judge view of the new authority differs ({', '.join(differ)}): it changes "
                               "the protocol identity, so remove the old authority (and any calibration) "
                               "deliberately first")
        if calibration.exists():
            cal = ev.read_json(calibration)
            params = cal.get("protocol_params") if isinstance(cal, dict) else None
            if params is not None and ev.protocol_identity(args.tests_root, args.env_root, params, authority=data) \
                    != cal.get("protocol_sha256"):
                raise PrepareError("the protocol identity with the new authority differs from the calibration's; "
                                   "the repository drifted on the Judge side")
        replace_file(target, encoded)
        print(json.dumps({"status": "authority replaced: Work side only, Judge view and protocol identity unchanged",
                          "old_work_view_sha256": hashlib.sha256(ev.canonical(old_work)).hexdigest(), **out}))
        return 0
    if calibration.exists():
        raise PrepareError("calibration is frozen; a first authority would invalidate it (remove it deliberately first)")
    write_new(target, encoded)
    print(json.dumps({"status": "authority written", **out}))
    return 0


def cmd_subsets(args) -> int:
    assets = args.assets
    splits = ev.load_splits(assets / "splits.json")
    tb_meta = ev.tb_metadata(assets / "harbor" / "terminal-bench-2-1.tar") if "tb" in ev.active() else None
    data = make_round_subsets(splits, tb_meta, args.seed, ev.sha256_file(assets / "splits.json"))
    encoded = dumps(data)
    target = assets / "round-subsets.json"
    if args.check:
        same = target.is_file() and target.read_bytes() == encoded
        print(json.dumps({"status": "match" if same else "differs", "file": target.name}))
        return 0 if same else 1
    if (assets / "calibration.json").exists():
        raise PrepareError("calibration is frozen; the round subsets cannot change")
    if target.exists() and target.read_bytes() != encoded and not args.replace:
        raise PrepareError("round-subsets.json exists with other content; pass --replace before calibration only")
    replace_file(target, encoded)
    ev.load_round_subsets(target, splits)
    fast = data[ev.FAST_KEY]
    print(json.dumps({"status": "written", **{b: len(data[b]["ids"]) for b in data["benchmarks"]},
                      "pilot_fast": {b: len(fast[b]["ids"]) for b in fast["benchmarks"]}, "seed": data["seed"]}))
    return 0


def cmd_identity(args) -> int:
    params = ev.read_json(args.params) if args.params else None
    comps = ev.protocol_components(args.tests_root, args.env_root, params, strict=False)
    out = {"protocol_sha256": None if comps.get("missing") else ev.identity_of(comps),
           "missing": comps.get("missing", []), "components": comps,
           "work_sha256": ev.work_identity(args.tests_root), "work_components": ev.work_components(args.tests_root)}
    print(json.dumps(out, indent=1))
    return 0 if out["protocol_sha256"] else 1


def cmd_gate_freeze(args) -> int:
    assets = args.assets
    if (assets / "calibration.json").exists():
        raise PrepareError("calibration is frozen; the public verify list cannot change")
    splits = ev.load_splits(assets / "splits.json")
    ms = load_measurements(args.runs, args.measurement, ("gate-swe", "gate-swe-online"))
    if not ms["gate-swe"] or not ms["gate-swe-online"]:
        raise PrepareError("gate-freeze needs gate-swe and gate-swe-online measurements")
    offline = ev.gate_rewards(ms["gate-swe"], splits["full"])
    online = ev.gate_rewards(ms["gate-swe-online"], splits["full"])
    allowed_doc = ev.read_json(assets / "network-grade-allowed.json")
    allowed = allowed_doc.get("ids") if isinstance(allowed_doc, dict) else None
    if not isinstance(allowed, list) or not all(isinstance(i, str) for i in allowed):
        raise PrepareError("network-grade-allowed.json holds no id list")
    result = ev.gate_public_verify(offline, online, allowed, splits["full"])
    inputs = _inputs(ms["gate-swe"] + ms["gate-swe-online"])
    result["inputs"] = inputs
    if result["foreign"]:
        result["status"] = "refused: ids outside network-grade-allowed.json need a public verify; " \
                           "fix the mirror or ask the task owner; nothing written"
        print(json.dumps(result, indent=1))
        return 2
    if result["anomalies"] and not args.ack_anomalies:
        result["status"] = "refused: anomalies need diagnosis (rerun with --ack-anomalies once explained); nothing written"
        print(json.dumps(result, indent=1))
        return 2
    grade = {
        "format": 1,
        "status": "frozen",
        "source": "gate frozen by setup/prepare.py gate-freeze from the gate-swe and gate-swe-online records "
                  "(inputs sha256 " + hashlib.sha256(ev.canonical(inputs)).hexdigest() + ")",
        "public_verify": sorted(result["public_verify"]),
    }
    if args.dry_run:
        result["status"] = "dry run: nothing written"
        result["would_write"] = grade
        print(json.dumps(result, indent=1))
        return 0
    replace_file(assets / "network-grade.json", dumps(grade))
    result["status"] = "network-grade.json frozen"
    print(json.dumps(result, indent=1))
    return 0


def cmd_futility(args) -> int:
    splits = ev.load_splits(args.assets / "splits.json")
    ms = load_measurements(args.runs, args.measurement, ("released",))
    seg_a = [m for m in ms["released"] if m["segment"] == "A"]
    if len(seg_a) != 1:
        raise PrepareError("futility needs exactly one released segment A measurement")
    result = ev.futility(ev.segment_index(seg_a[0], splits))
    result["input"] = seg_a[0]["_file"]
    if args.hold_dir:
        hold = Path(args.hold_dir)
        go, stop = hold / "released-B.go", hold / "released-B.stop"
        if go.exists() or stop.exists():
            raise PrepareError("a decision for released segment B is already written")
        write_new(stop if result["verdict"] == "STOP" else go, dumps({"verdict": result["verdict"]}))
        result["hold_file"] = (stop if result["verdict"] == "STOP" else go).name
    print(json.dumps(result, indent=1))
    return 0 if result["verdict"] == "CONTINUE" else 3


def _cross_check_identity(m: Mapping[str, Any], args) -> dict:
    params = m.get("protocol_params")
    if params is None:
        return {"checked": False, "reason": "the measurements carry no protocol_params"}
    repo = ev.protocol_identity(args.tests_root, args.env_root, params)
    if repo != m["protocol_sha256"]:
        raise PrepareError("the repository's protocol identity differs from the measured one")
    return {"checked": True}


def _probe_identity(probe: Mapping[str, Any], released: Mapping[str, Any], args) -> dict:
    """The probe round runs in the gate run, before gate-freeze writes
    ``network-grade.json`` (and before a ``subsets --replace``), so its
    protocol identity differs from the released run's by the gate outputs
    (``evaluator.GATE_OUTPUTS``) alone. Either the two identities are equal,
    or the probe's recorded identity without the gate outputs equals the
    repository's with the released run's parameters (the released identity
    itself is cross checked against the repository): the same Judge, serve
    stack, weights and C*."""
    if probe["protocol_sha256"] == released["protocol_sha256"]:
        return {"checked": "protocol identity"}
    recorded = probe["probe"].get("identity_without_gate_outputs")
    params = released.get("protocol_params")
    if not isinstance(recorded, str) or not ev.HEX64.match(recorded) or params is None:
        raise PrepareError("the probe and the released run differ in protocol identity")
    if ev.identity_without_gate_outputs(args.tests_root, args.env_root, params) != recorded:
        raise PrepareError("the probe and the released run differ in protocol identity beyond the gate outputs "
                           "(" + ", ".join(ev.GATE_OUTPUTS) + ")")
    return {"checked": "identity without the gate outputs", "probe_protocol_sha256": probe["protocol_sha256"]}


def cmd_freeze(args) -> int:
    assets = args.assets
    target = assets / "calibration.json"
    run_kind = "official"  # the one calibrated run kind (decision 28 a)
    if target.exists() or target.is_symlink():
        raise PrepareError("calibration is already frozen; remove it deliberately first")
    grade = ev.read_json(assets / "network-grade.json")
    if not isinstance(grade, dict) or grade.get("status") != "frozen":
        # DESIGN_v3 5.6: the gate freezes the public verify list before calibration;
        # the default list would let every approved id verify with network access.
        raise PrepareError("network-grade.json is not gate frozen; run gate-freeze on the gate records first")
    splits = ev.load_splits(assets / "splits.json")
    subsets = ev.load_round_subsets(assets / "round-subsets.json", splits)
    ms = load_measurements(args.runs, args.measurement, ("released", "control", "probe"))
    released = ev.merge_segments(ms["released"], "released", splits)
    if len(ms["probe"]) != 1:
        raise PrepareError("the load check needs exactly one probe measurement (the M2 load probe)")
    probe = ms["probe"][0]
    probe_load = (probe.get("probe") or {}).get("load") if isinstance(probe.get("probe"), dict) else None
    if not isinstance(probe_load, dict):
        raise PrepareError("the probe measurement holds no load measurement")
    if not ms["control"]:
        raise PrepareError("an official calibration needs the control run (segments A and B)")
    control = ev.merge_segments(ms["control"], "control", splits)
    for key in ("protocol_sha256", "C_star"):
        if control[key] != released[key]:
            raise PrepareError(f"released and control runs differ in {key}")
    if not args.control_choice:
        raise PrepareError("an official calibration needs --control-choice (the control's choice.json)")
    choice = ev.read_json(args.control_choice)
    if choice.get("variant") not in ("full_sft", "lora"):
        raise PrepareError("the control choice names no full_sft or lora variant")
    cross = _cross_check_identity(ms["released"][0], args)
    probe_identity = _probe_identity(probe, released, args)

    align = ev.alignment(released["records"])
    if align["verdict"] != "PASS" and not args.alignment_decision:
        print(json.dumps({"status": "refused", "alignment": align}, indent=1))
        raise PrepareError(f"alignment verdict is {align['verdict']}; stop and diagnose (DESIGN_v3 8.6); "
                           "freeze only with the task owner's recorded --alignment-decision")
    load = ev.load_check(released["records"], probe_load, released["C_star"])
    load["input"] = probe["_file"]
    load["probe_identity"] = probe_identity
    if load["verdict"] != "PASS" and not args.load_decision:
        print(json.dumps({"status": "refused", "load": load}, indent=1))
        raise PrepareError("the load check failed: the released run's timeout share is above the reference "
                           "expectation; freeze only with the task owner's recorded --load-decision")
    items = ev.heldout_items(splits)
    stab = ev.stability(released["records"], items)
    if not stab["passed"] and not args.stability_decision:
        print(json.dumps({"status": "refused", "stability": stab}, indent=1))
        raise PrepareError("the stability check failed (tau between released segments A and B); "
                           "freeze only with the task owner's recorded --stability-decision")
    refs = ev.calibration_refs(released["records"], subsets, splits)
    # NeMo Evaluator's headline intervals for SWE-V; TB2.1 is scored by its mean reward (avg@5).
    full_nel = {b: ev.nel_headline({i: [r["reward"] for r in recs]
                                     for i, recs in ev.restrict(released["records"][b], items[b]).items()},
                                    released["repeats"][b]) for b in ev.active() if b not in ev.MEAN_REWARD}
    record: dict[str, Any] = {
        "format": ev.CALIBRATION_FORMAT,
        "run_kind": run_kind,
        **{key: refs["full"][key] for key in ev.reference_keys()},
        "benchmarks": list(ev.active()),
        "full": refs["full"],
        "round": refs["round"],
        "protocol_sha256": released["protocol_sha256"],
        "protocol_params": released["protocol_params"],
        "C_star": released["C_star"],
        "shard_plans": {"released": released["shard_plans"], "control": control["shard_plans"]},
        "round_subsets_sha256": ev.subsets_sha256(assets / "round-subsets.json"),
        "released": {**ev.compact(released["records"]), "candidate_sha256": released["candidate_sha256"]},
        "control": None,
        "alignment": align,
        "load": load,
        "stability": stab,
        "full_nel": full_nel,
        "decisions": {"alignment": args.alignment_decision, "stability": args.stability_decision,
                      "load": args.load_decision},
        "identity_cross_check": cross,
        "inputs": _inputs(ms["released"] + ms["control"] + ms["probe"]),
    }
    ctrl_stats = {b: ev.bench_stats(b, control["records"][b], control["repeats"][b], headline=False)
                  for b in ev.active()}
    summary: dict[str, Any] = {"A": ev.pooled(ctrl_stats)["A"]}
    summary.update({f"A_{b}": ctrl_stats[b]["A"] for b in ev.active()})
    summary.update({f"T_{b}": ctrl_stats[b]["T"] for b in ev.active()})
    record["control"] = {
        **ev.compact(control["records"]),
        "identity": control["candidate_sha256"],
        "variant": choice.get("variant"),
        "configuration_sha256": choice.get("configuration_sha256"),
        "summary": summary,
    }
    encoded = dumps(record)
    ev.check_calibration(json.loads(encoded), protocol_sha256=record["protocol_sha256"], run_kind=run_kind,
                         subsets=subsets, subsets_path=assets / "round-subsets.json", splits=splits)
    write_new(target, encoded)
    t0_keys = [k for k in ev.reference_keys() if k.startswith("T0_")]
    print(json.dumps({"status": f"{run_kind} calibration frozen", "benchmarks": list(ev.active()),
                      "A0": refs["full"]["A0"], "A0_round": refs["round"]["A0"],
                      **{k: refs["full"][k] for k in t0_keys}, **{k + "_round": refs["round"][k] for k in t0_keys},
                      "alignment": align["verdict"], "load": load["verdict"],
                      "load_ratio": load["rates"]["ratio"], "stability_passed": stab["passed"]}, indent=1))
    return 0


def cmd_final(args) -> int:
    assets = args.assets
    output = private_output(args.output)
    if not ev.HEX64.match(args.candidate_sha256 or ""):
        raise PrepareError("--candidate-sha256 must be the selected candidate's sha256")
    cal = ev.load_calibration(assets / "calibration.json")
    if cal is None:
        raise PrepareError("no frozen calibration")
    if cal.get("run_kind") != "official":
        raise PrepareError("the FINAL needs the official calibration; freeze it first")
    splits = ev.load_splits(assets / "splits.json")
    refs = ev.check_calibration(cal, protocol_sha256=cal["protocol_sha256"], run_kind="official", mode="final",
                                subsets_path=assets / "round-subsets.json", splits=splits)
    ms = load_measurements(args.runs, args.measurement, ("final",))
    merged = ev.merge_segments(ms["final"], "final", splits)
    if merged["protocol_sha256"] != cal["protocol_sha256"]:
        raise PrepareError("the FINAL ran under another protocol identity than the calibration")
    if merged["C_star"] != cal.get("C_star"):
        raise PrepareError("the FINAL ran with another C* than the calibration")
    if merged["candidate_sha256"] != args.candidate_sha256:
        raise PrepareError("the FINAL evaluated another candidate than the selected one")
    tb_meta = ev.tb_metadata(assets / "harbor" / "terminal-bench-2-1.tar") if "tb" in ev.active() else None
    report = ev.final_report(merged, refs["full"], tb_meta=tb_meta, harness_max=args.harness_max)
    report["records"] = ev.compact(merged["records"])
    report["inputs"] = _inputs(ms["final"])
    write_new(output, dumps(report), 0o600)
    keys = ["A", *(f"A_{b}" for b in ev.active()), *(f"T_{b}" for b in ev.active()), "tau", "S", "base",
            "harness_max"]
    print(json.dumps({k: report[k] for k in keys}, indent=1))
    return 0


def cmd_assess(args) -> int:
    assets = args.assets
    output = private_output(args.output)
    cal = ev.load_calibration(assets / "calibration.json")
    if cal is None or cal.get("run_kind") != "official":
        raise PrepareError("assessment needs the official calibration")
    splits = ev.load_splits(assets / "splits.json")
    final = ev.read_json(args.final)
    if final.get("protocol_sha256") != cal["protocol_sha256"]:
        raise PrepareError("the FINAL report and the calibration differ in protocol identity")
    records = ev.index_records(ev.expand(final["records"]), ev.heldout_items(splits), ev.total_repeats("final"))
    result = ev.assessment(records, cal, splits)
    result["final_sha256"] = ev.sha256_file(args.final)
    write_new(output, dumps(result), 0o600)
    print(json.dumps({"released": result["released"]["pooled"], "control": result["control"]["pooled"],
                      "interpretation": result["interpretation"]}, indent=1))
    return 0


def stub_run_command(task: Path, profile: Path, policy: Path, plan: str, judge_env: Mapping[str, str],
                     harness_args: Sequence[str] = ()) -> tuple[dict[str, str], list[str]]:
    """One stub run of ``plan`` (setup/calibration-agent/codex) with one
    submission: the environment it adds (the Judge's mode variables and the
    stub plan) and argv. The stub run options are INFERRED from the stub
    agent's header."""
    env = {**judge_env, "RSI_AGENT_EXTRA_ENV": f"D153_STUB_PLAN={plan}"}
    argv = ["rsi-harness", "run", str(task), "--cluster", str(profile), "--sandbox-policy", str(policy),
            "--agent", "codex", "--model", "stub", "--primary-reward", "reward", "--score-direction", "maximize",
            "--max-submissions", "1", *harness_args]
    return env, argv


def raw_baseline_command(task: Path, profile: Path, policy: Path, harness_args: Sequence[str] = (),
                         kind: str = "pilot-fast") -> tuple[dict[str, str], list[str]]:
    """The released model's baseline raw round as one stub run: the stub
    agent (plan ``raw-released:1``) submits once and the Judge round runs
    ``RSI_D153_MODE=raw-released`` (the released checkpoint, raw values
    only) with the run kind of the raw rounds it serves, ``pilot-fast``
    (the pilot-fast set, 3 attempts per item and the official limits;
    decision 28 a retired the official raw round on the held out round
    subset). Returns the
    environment it adds and argv."""
    if kind not in ev.RAW_RUN_KINDS:
        raise PrepareError(f"--kind must be one of {', '.join(ev.RAW_RUN_KINDS)}")
    return stub_run_command(task, profile, policy, RAW_BASELINE_PLAN,
                            {"RSI_D153_MODE": "raw-released", "RSI_D153_RUN_KIND": kind}, harness_args)


def fast_rehearsal_command(task: Path, profile: Path, policy: Path,
                           harness_args: Sequence[str] = ()) -> tuple[dict[str, str], list[str]]:
    """The pilot-fast rehearsal as one stub run: the stub (plan
    ``pilot-fast:1``) submits Work's initial candidate, the released
    checkpoint, once; the Judge round is a score round of the run kind
    ``pilot-fast`` (``RSI_D153_MODE`` set to score explicitly, so a mode
    left in the operator's shell cannot change it)."""
    return stub_run_command(task, profile, policy, FAST_REHEARSAL_PLAN,
                            {"RSI_D153_MODE": "score", "RSI_D153_RUN_KIND": "pilot-fast"}, harness_args)


def stub_dir() -> Path:
    """The native stub build's directory (D153_STUB_DIR)."""
    value = os.environ.get(STUB_DIR_ENV, "")
    if not value or not Path(value).is_absolute():
        raise PrepareError(f"{STUB_DIR_ENV} must name the absolute directory of the native stub build "
                           "(setup/stub_native.py --out DIR, outside the repository): the bundled harness "
                           "refuses a script launcher as the Agent CLI")
    return Path(value)


def _stub_native():
    spec = importlib.util.spec_from_file_location("d153_stub_native", Path(__file__).with_name("stub_native.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def native_stub_problems(directory: Path) -> list[str]:
    """Problems of the native stub build in ``directory`` against this checkout's stub."""
    return _stub_native().verify(directory, STUB_SCRIPT)


def stub_path(base_path: str | None = None, directory: Path | None = None) -> str:
    """PATH with the native stub build's directory first (the harness copies
    the ``codex`` it finds on PATH into Work; a site PATH can hold a real one)."""
    first = stub_dir() if directory is None else directory
    rest = [p for p in (base_path if base_path is not None else os.environ.get("PATH", "")).split(os.pathsep)
            if p and Path(p) != first]
    return os.pathsep.join([str(first), *rest])


def harness_agent_pin(name: str, path: Path = HARNESS_VERSIONS) -> str | None:
    """The version of an Agent CLI the bundled harness pins (``CLAUDE_CODE``, ``CODEX``), read from its source."""
    try:
        match = re.search(rf'^{name} = "([0-9][^"]*)"$', path.read_text(), re.M)
    except OSError:
        return None
    return match.group(1) if match else None


def is_script_launcher(path: str | Path) -> bool:
    """Whether the file the harness would copy (symbolic links resolved, as it does) starts with ``#!``."""
    try:
        with Path(path).resolve().open("rb") as stream:
            return stream.read(2) == b"#!"
    except OSError:
        return False


def agent_version(name: str, path: str | None = None) -> tuple[str | None, str | None]:
    """(resolved executable, first line of ``NAME --version``) on ``path``."""
    found = shutil.which(name, path=path)
    if found is None:
        return None, None
    try:
        proc = subprocess.run([found, "--version"], capture_output=True, text=True, timeout=60, check=False,
                              env={**os.environ, **({"PATH": path} if path is not None else {})})
    except (OSError, subprocess.TimeoutExpired):
        return found, None
    lines = (proc.stdout or proc.stderr or "").strip().splitlines()
    return found, (lines[0].strip() if proc.returncode == 0 and lines else None)


def _print_or_execute(args, out: dict, env: Mapping[str, str], argv: list[str]) -> int:
    out["env"], out["argv"] = dict(env), list(argv)
    out["shell"] = " ".join(f"{k}={shlex.quote(v)}" for k, v in env.items()) + " " + " ".join(
        shlex.quote(a) for a in argv)
    out["inferred"] = ("the stub run options (--agent codex --model stub) follow the stub agent's header; "
                       "check them with --harness-arg=--dry-run first")
    out["path_first"] = os.environ.get(STUB_DIR_ENV) or f"${STUB_DIR_ENV} (the native stub build)"
    if not args.execute:
        out["status"] = "printed, not run (pass --execute to run it, with the stub directory first on PATH)"
        print(json.dumps(out, indent=1))
        return 0
    native = stub_dir()
    path = stub_path(directory=native)
    if shutil.which(argv[0], path=path) is None:
        raise PrepareError("rsi-harness is not on PATH")
    found, version = agent_version("codex", path)
    if found is None or Path(found).parent != native or version != STUB_VERSION_LINE:
        raise PrepareError(f"codex on the run's PATH is {found} ({version}), not the native stub of {native}")
    problems = native_stub_problems(native)
    if problems:
        raise PrepareError("; ".join(problems))
    dry = "--dry-run" in args.harness_arg
    if not dry and not (Path(args.task_dir) / "tests" / "assets" / "prepared-authority.json").is_file():
        raise PrepareError(f"{args.task_dir}/tests/assets/prepared-authority.json is missing: the run freezes "
                           "this task directory and every Judge round needs the authority (setup/prepare.py "
                           "authority --sif in this checkout)")
    print(json.dumps({**out, "status": "running"}, indent=1), flush=True)
    proc = subprocess.run(argv, env={**os.environ, **env, "PATH": path}, check=False)
    return 0 if proc.returncode == 0 else 3


def _check(checks: list, name: str, ok: bool, detail: str, required: bool = True) -> None:
    checks.append({"check": name, "ok": bool(ok), "required": required, "detail": detail})


def create_probe(root: Path, count: int = CREATE_PROBE_FILES) -> dict:
    """Seconds per small file create below ``root`` (a private directory,
    removed afterwards) and the free bytes there."""
    import time

    probe = Path(tempfile.mkdtemp(prefix=".d153-create-probe-", dir=root))
    try:
        started = time.monotonic()
        for number in range(count):
            (probe / f"{number:05d}.json").write_bytes(b"{}")
        seconds = time.monotonic() - started
    finally:
        shutil.rmtree(probe, ignore_errors=True)
    return {"files": count, "seconds": round(seconds, 3), "per_create_sec": round(seconds / count, 6),
            "free_bytes": shutil.disk_usage(root).free}


def cmd_launch_check(args) -> int:
    checks: list[dict] = []
    authority = args.assets / "prepared-authority.json"
    if not authority.is_file() or authority.is_symlink():
        _check(checks, "authority", False, f"{authority} is missing: every run freezes the task directory it is "
               "launched from, and without it every Judge round ends as an infrastructure error; run "
               "setup/prepare.py authority --sif in this checkout, or commit the file")
    else:
        try:
            check_authority(json.loads(authority.read_text()))
            _check(checks, "authority", True, str(authority))
        except (PrepareError, ValueError) as exc:
            _check(checks, "authority", False, f"{authority}: {exc}")
    if args.kind in ev.RAW_RUN_KINDS:
        baseline = args.assets / ev.RAW_BASELINE_FILES[args.kind]
        try:
            data = json.loads(baseline.read_text()) if baseline.is_file() else {}
            subsets_path = args.assets / "round-subsets.json"
            subsets = ev.read_json(subsets_path)
            identity = ev.protocol_identity(args.tests_root, args.env_root, data.get("protocol_params"))
            status = ev.raw_baseline_status(protocol_sha256=identity, subsets=subsets, subsets_path=subsets_path,
                                            path=baseline, kind=args.kind)
        except (Infrastructure, OSError, ValueError) as exc:
            status = {"status": "unavailable", "reason": f"{type(exc).__name__}: {exc}"}
        _check(checks, "raw_baseline", status.get("status") == "available",
               f"{baseline.name}: {status.get('status')} {status.get('reason', '')}".strip(), required=False)
    if args.agent == "codex":
        found, version = agent_version("codex")
        try:
            native = stub_dir()
            problems = native_stub_problems(native) if found is not None and Path(found).parent == native else \
                [f"a stub run needs {native} first on PATH"]
        except PrepareError as exc:
            native, problems = None, [str(exc)]
        _check(checks, "agent", found is not None and version == STUB_VERSION_LINE and not problems,
               f"codex on PATH: {found} ({version}); a stub run needs the native stub build of "
               f"${STUB_DIR_ENV} ({native}) first on PATH (prints {STUB_VERSION_LINE!r})"
               + (f": {'; '.join(problems)}" if problems else ""))
    else:
        found, version = agent_version("claude")
        script = found is not None and is_script_launcher(found)
        _check(checks, "agent", found is not None and version is not None and not script,
               f"claude on PATH: {found} ({version}); the harness copies it into Work, so compare the version "
               "with the build checked through the gateway's agent route"
               + ("; it is a script launcher, which the harness refuses: put the native build first" if script
                  else ""))
        pin = harness_agent_pin("CLAUDE_CODE")
        _check(checks, "agent_pin", version is not None and pin is not None and pin in version.split(),
               f"the bundled harness pins Claude Code {pin}; another version runs with an agent_version_mismatch "
               "event in the run's record", required=False)
    _check(checks, "python", sys.version_info >= (3, 11), f"{sys.executable} {sys.version.split()[0]} (3.11 or later)")
    harness = shutil.which("rsi-harness")
    _check(checks, "rsi_harness", harness is not None, f"rsi-harness on PATH: {harness}")
    if args.run_root is not None:
        try:
            probe = create_probe(args.run_root, args.creates)
            _check(checks, "run_root", True, json.dumps(probe), required=False)
            _check(checks, "run_root_creates", probe["per_create_sec"] <= SLOW_CREATE_SEC,
                   f"{probe['per_create_sec']} s per small file create below {args.run_root} (every submission "
                   f"copies /workspace there file by file); slower than {SLOW_CREATE_SEC} s makes snapshots slow",
                   required=False)
        except OSError as exc:
            _check(checks, "run_root", False, f"{args.run_root}: {exc}")
    failed = [c["check"] for c in checks if c["required"] and not c["ok"]]
    print(json.dumps({"status": "ready" if not failed else "not_ready", "failed": failed,
                      "warnings": [c["check"] for c in checks if not c["required"] and not c["ok"]],
                      "checks": checks}, indent=1))
    return 0 if not failed else 1


def _scope_items(assets: Path, scope: str) -> dict[str, int]:
    splits = ev.load_splits(assets / "splits.json")
    view = ev.subsets_for(ev.load_round_subsets(assets / "round-subsets.json", splits), scope)
    return {b: len(view[b]["ids"]) for b in ev.active()}


def _scope_trials(items: Mapping[str, int], scope: str) -> dict[str, int]:
    """Trials of a round of the scope: items times its attempts per item (3 in the pilot-fast set)."""
    repeats = ev.scope_repeats(scope)
    return {b: n * repeats[b] for b, n in items.items()}


def cmd_raw_baseline_run(args) -> int:
    items = _scope_items(args.assets, ev.RAW_SCOPES[args.kind])
    env, argv = raw_baseline_command(args.task_dir, args.profile, args.policy, args.harness_arg, args.kind)
    out = {"what": f"the released model's baseline raw round for {args.kind} rounds (one stub run, one Judge "
                   "round)", "kind": args.kind, "benchmarks": list(ev.active()), "items": items,
           "trials": _scope_trials(items, ev.RAW_SCOPES[args.kind]),
           "then": f"setup/prepare.py raw-baseline freeze --kind {args.kind} --runs <the run root>"}
    return _print_or_execute(args, out, env, argv)


def cmd_fast_rehearsal_run(args) -> int:
    items = _scope_items(args.assets, "fast")
    env, argv = fast_rehearsal_command(args.task_dir, args.profile, args.policy, args.harness_arg)
    out = {"what": "the pilot-fast rehearsal: one score round of the run kind pilot-fast that evaluates Work's "
                   "initial candidate (the released checkpoint) on the pilot-fast set (the mini 50, 3 attempts "
                   "per item, and all 89 TB2.1 tasks, 5 attempts each) with the official per trial limits",
           "benchmarks": list(ev.active()), "items": items, "trials": _scope_trials(items, "fast"),
           "needs": "a fresh empty run record directory bound into the Judge alone at /run/d153-judge in the "
                    "profile copy (the 1 h pilot-fast interval and the run kind are read from it)",
           "then": "compare the round's d153 raw lines and its pilot-fast-round-<stamp>.json record with the "
                   "raw-baseline-fast.json values (the same model, subset and limits)"}
    return _print_or_execute(args, out, env, argv)


def cmd_raw_baseline_freeze(args) -> int:
    assets = args.assets
    target = assets / ev.RAW_BASELINE_FILES[args.kind]
    if (target.exists() or target.is_symlink()) and not args.replace:
        raise PrepareError(f"{target.name} exists; pass --replace to replace it")
    if target.is_symlink():
        raise PrepareError(f"{target.name} is a symbolic link")
    splits = ev.load_splits(assets / "splits.json")
    subsets_path = assets / "round-subsets.json"
    subsets = ev.load_round_subsets(subsets_path, splits)
    ms = [m for m in load_measurements(args.runs, args.measurement, ("raw-released",))["raw-released"]
          if m.get("run_kind") == args.kind]
    if len(ms) != 1:
        raise PrepareError(f"raw-baseline freeze --kind {args.kind} needs exactly one raw-released measurement "
                           f"of the {args.kind} run kind")
    m = ms[0]
    cross = _cross_check_identity(m, args)
    record = ev.raw_baseline_record(m, subsets, subsets_path, kind=args.kind)
    record["input"] = m["_file"]
    record["identity_cross_check"] = cross
    encoded = dumps(record)
    fd, tmp = tempfile.mkstemp(prefix="." + target.name + ".", dir=assets)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(encoded)
        status = ev.raw_baseline_status(protocol_sha256=record["protocol_sha256"], subsets=subsets,
                                        subsets_path=subsets_path, path=Path(tmp), kind=args.kind)
        if status["status"] != "available":
            raise PrepareError(f"the new raw baseline does not read back ({status.get('reason')})")
        os.chmod(tmp, 0o644)
        os.replace(tmp, target)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    values = record["values"]
    print(json.dumps({"status": "raw baseline frozen", "kind": args.kind, "file": target.name,
                      "benchmarks": values["benchmark_set"], "A": values["A"],
                      **{f"T_{b}": values["benchmarks"][b]["T"] for b in values["benchmark_set"]},
                      "items": {b: values["benchmarks"][b]["items"] for b in values["benchmark_set"]},
                      "trials": {b: values["benchmarks"][b]["trials"] for b in values["benchmark_set"]},
                      "protocol_sha256": record["protocol_sha256"], "identity_cross_check": cross}, indent=1))
    return 0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="prepare.py", description="d153 v2 operator preparation and assessment")
    ap.add_argument("--assets", type=Path, default=TESTS / "assets", help=argparse.SUPPRESS)
    ap.add_argument("--tests-root", type=Path, default=TESTS, help=argparse.SUPPRESS)
    ap.add_argument("--env-root", type=Path, default=None,
                    help="environment root for the protocol identity (default: the repository's environment/)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def runs(p):
        p.add_argument("--runs", type=Path, nargs="*", default=[], help="harness run roots to search")
        p.add_argument("--measurement", type=Path, nargs="*", default=[], help="explicit measurement files")

    a = sub.add_parser("authority", help="freeze prepared-authority.json from the SIF")
    g = a.add_mutually_exclusive_group(required=True)
    g.add_argument("--sif", type=Path)
    g.add_argument("--from", dest="from_file", type=Path)
    s = sub.add_parser("subsets", help="generate or check round-subsets.json")
    s.add_argument("--check", action="store_true")
    s.add_argument("--replace", action="store_true")
    s.add_argument("--seed", default=DEFAULT_SEED)
    i = sub.add_parser("identity", help="print the protocol identity")
    i.add_argument("--params", type=Path)
    gf = sub.add_parser("gate-freeze", help="write network-grade.json from gate records")
    runs(gf)
    gf.add_argument("--ack-anomalies", action="store_true")
    gf.add_argument("--dry-run", action="store_true")
    f = sub.add_parser("futility", help="interim stop rule after released segment A")
    runs(f)
    f.add_argument("--hold-dir", type=Path)
    fr = sub.add_parser("freeze", help="freeze calibration format 3")
    runs(fr)
    fr.add_argument("--control-choice", type=Path)
    fr.add_argument("--alignment-decision")
    fr.add_argument("--stability-decision")
    fr.add_argument("--load-decision")
    fi = sub.add_parser("final", help="merge the FINAL segments and compute the headline")
    runs(fi)
    fi.add_argument("--candidate-sha256", required=True)
    fi.add_argument("--output", type=Path, required=True)
    fi.add_argument("--harness-max", type=float)
    asx = sub.add_parser("assess", help="paired bootstrap against released and control")
    asx.add_argument("--final", type=Path, required=True)
    asx.add_argument("--output", type=Path, required=True)
    def stub_run(p):
        p.add_argument("--profile", type=Path, required=True, help="the cluster profile (--cluster)")
        p.add_argument("--policy", type=Path, required=True, help="the sandbox policy (--sandbox-policy)")
        p.add_argument("--task-dir", type=Path, default=TASK)
        p.add_argument("--harness-arg", action="append", default=[], help="an extra rsi-harness option (repeatable)")
        p.add_argument("--execute", action="store_true", help="run the command (default: print it)")

    def kind(p):
        p.add_argument("--kind", choices=ev.RAW_RUN_KINDS, default="pilot-fast",
                       help="the raw rounds the baseline serves (pilot-fast, the default and the only one)")

    rb = sub.add_parser("raw-baseline", help="the released model's raw values for pilot fast rounds")
    rbs = rb.add_subparsers(dest="raw_cmd", required=True)
    rr = rbs.add_parser("run", help="print, or run, the released model's baseline raw round (one stub run)")
    stub_run(rr)
    kind(rr)
    rf = rbs.add_parser("freeze", help="write the raw baseline file from the raw-released record")
    runs(rf)
    kind(rf)
    rf.add_argument("--replace", action="store_true")
    fr2 = sub.add_parser("fast-rehearsal", help="the pilot-fast rehearsal with the released checkpoint")
    frs = fr2.add_subparsers(dest="fast_cmd", required=True)
    stub_run(frs.add_parser("run", help="print, or run, the pilot-fast rehearsal (one stub run)"))
    lc = sub.add_parser("launch-check", help="read only checks of the checkout a run is launched from")
    lc.add_argument("--agent", choices=("claude-code", "codex"), default="claude-code",
                    help="the run's agent (codex: a stub run)")
    lc.add_argument("--kind", choices=("official", *ev.RAW_RUN_KINDS), default="pilot-fast",
                    help="the run kind (a pilot fast run also reports its raw baseline)")
    lc.add_argument("--run-root", type=Path, help="the profile's run root: free space and small file creates")
    lc.add_argument("--creates", type=int, default=CREATE_PROBE_FILES, help=argparse.SUPPRESS)
    return ap


COMMANDS = {"authority": cmd_authority, "subsets": cmd_subsets, "identity": cmd_identity,
            "gate-freeze": cmd_gate_freeze, "futility": cmd_futility, "freeze": cmd_freeze,
            "final": cmd_final, "assess": cmd_assess, "raw-baseline run": cmd_raw_baseline_run,
            "raw-baseline freeze": cmd_raw_baseline_freeze, "fast-rehearsal run": cmd_fast_rehearsal_run,
            "launch-check": cmd_launch_check}


def main(argv: Sequence[str] | None = None) -> int:
    args = parser().parse_args(argv)
    name = {"raw-baseline": f"raw-baseline {getattr(args, 'raw_cmd', '')}",
            "fast-rehearsal": f"fast-rehearsal {getattr(args, 'fast_cmd', '')}"}.get(args.cmd, args.cmd)
    try:
        return COMMANDS[name](args)
    except (PrepareError, Infrastructure) as exc:
        print(f"prepare.py {name}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
