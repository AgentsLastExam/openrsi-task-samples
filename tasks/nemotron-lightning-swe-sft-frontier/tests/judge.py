"""The d153 Judge round driver (DESIGN_v3 sections 2 and 3; WP7; V3_PLAN.md
WP-v3-5).

One Judge round is one mode, chosen by the operator only variable
``RSI_D153_MODE`` (``test.sh`` validates it). The round runs NeMo Evaluator
``230c8411`` itself as shard processes (``shards.py``) against the vLLM
0.26.0 server of ``serve.py`` and the Daytona sandboxes of the harness broker
for SWE-bench Verified, then the Terminal-Bench 2.1 phase (``tb21.py``:
Harbor 0.23.0 with AutoEnvScaling's Pi agent in the d153 broker backed
environment, through ``tbrun.py`` in the Harbor venv and the phase's token
proxy ``tbproxy.py``), builds the trial records (I8), finalizes the token
ledger (``ledger.py``) over both, and hands the records to ``evaluator.py``
for the score, the feedback and the measurement summary.

Benchmark set (V3_PLAN.md, WP-v3-5): SWE-bench Verified and Terminal-Bench
2.1, ``shards.ACTIVE_BENCHMARKS``, read at call time by every plan below.
SWE-bench Verified runs as NeMo Evaluator shards (unchanged from v2);
Terminal-Bench 2.1 runs as one phase after the shards (``PHASE_BENCHMARKS``):
all 89 tasks x 5 attempts in score, pilot-fast and the segments that carry
it, 75 trials at once, dispatched longest cap first, each attempt retried
on an infrastructure error only while the round deadline fits it; an
attempt without a reward, or whose model calls (recorded by the phase's
proxy) show a request on the deny list, scores 0 (``tb21.py``). ``A = (A_swe + A_tb) / 2``
(``evaluator.py``).

Modes (DESIGN_v3 2.2, with the task owner's decisions of 2026-10-05 and 06)
---------------------------------------------------------------------------
``score``            candidate; public feedback and ``reward.json``.
                     ``RSI_D153_RUN_KIND`` is ``official`` or
                     ``pilot-fast`` (decision 28 a retired ``pilot`` and
                     ``pilot-raw``: every pilot rung runs ``pilot-fast``).
                     An official round evaluates the FIXED round subset of
                     ``tests/assets/round-subsets.json`` (SWE-V 150 of the
                     450 held out, one trial each, and all 89 TB2.1 tasks,
                     5 attempts each), scored with S against the official
                     calibration. A pilot fast round
                     (decisions 25, 26 and 30) is an unofficial raw round
                     on the swe-bench-verified-mini 50 (``FAST_SETS``:
                     the ``mini`` split, Work's dev set, never a held out
                     item; the ``pilot_fast`` section of the round
                     subsets file), every item ``FAST_REPEATS`` (3) times
                     with the official per trial limits (the recipe's
                     own, nothing lowered: the generated NeMo Evaluator
                     config is the official round's but for its
                     repeats), plus all 89 TB2.1 tasks x 5 like an
                     official round (TB2.1 has no split disjoint from its
                     scored tasks; disclosed), 150 SWE-V trials in the
                     official round's shard plan (5 shards of 10 items x
                     3 = 30 trials each at the recipe's 15 per shard, 2
                     waves like an official round, ``PILOT_FAST_WAVES``),
                     a 1 h interval, raw A (the mean over the attempts of
                     the per attempt accuracy, with its standard error
                     across items) and the mean output tokens per trial
                     only (no calibration, no gate freeze, never S; every
                     line says raw; ``reward.json`` holds raw A), the
                     released model's raw values from
                     ``raw-baseline-fast.json`` when it holds them for this
                     protocol identity, and every public line labeled
                     ``label=unofficial`` (below). The four mini instances
                     whose official tests reach public hosts verify with
                     the Judge's public verify list like every other round
                     (preflight 9). A frozen official calibration does not
                     stop a pilot fast round (decision 17: the calibration
                     may come before the pilot rungs); a run record of
                     another run kind refuses it like any other. Pilot fast
                     rounds also leave an operator record in the round
                     snapshot. Every run kind obeys its scored round
                     interval below.
``released``         the released checkpoint, segment A, B or C of the
                     alignment and calibration plan over the full 500 SWE-V
                     (A, B: 2 repeats; C: 1; 500 x 5 in total) and, in
                     segment C only, the 89 TB2.1 tasks x 5 (V3_PLAN.md:
                     the segments of two SWE-V repeats carry no TB2.1
                     trial, so every segment fits the round timeout).
``control``          the control candidate, segments A, B over the 450 held
                     out (2 and 1 repeats; 450 x 3), TB2.1 89 x 5 in B.
``final``            the selected candidate, segments A, B, C over the 450
                     (450 x 5 in total), TB2.1 89 x 5 in C.
``raw-released``     the released checkpoint on the pilot-fast set (the mini
                     50) with the official limits, 3 attempts per item like
                     a pilot fast round, raw values only: the baseline of
                     pilot fast rounds (``setup/prepare.py raw-baseline
                     --kind pilot-fast``); no calibration, no gate freeze,
                     no candidate, no run record; only with the run kind
                     ``pilot-fast``, so its lines are labeled unofficial
                     and it never touches the held out set.
``gate-swe``         no model: NeMo Evaluator's oracle solver replays the
                     gold ``solve.sh`` and an empty one for all 500 SWE-V
                     instances; every verify offline with the mirror.
``gate-swe-online``  the same 1000 verifies in public verify sandboxes whose
                     package installs and other traffic go through the
                     operator's recording gateway (``D153_GATE_ONLINE_ENV``).
``gate-tb21``        no model: Harbor's oracle agent with the gold and with
                     an empty ``solve.sh`` for the 89 TB2.1 tasks, once per
                     task, in the TB2.1 phase (an operator mode); the
                     record keeps which oracles pass and the hosts each
                     verifier's output names.
``probe``            the released checkpoint: serving parity rows and the
                     load probe, which measures the per stream decode rates
                     at C* and at the reference load for the calibration's
                     load check and disclosure (C* stays 75); no sandbox.
``smoke``            the released checkpoint: 3 SWE-V and 3 TB2.1 trials
                     named by ``RSI_D153_SUBSET``; timing and wiring only.

Stub runs (``setup/calibration-agent/codex``) keep the run level
``RSI_D153_MODE`` at the plan's family (``released``, ``control``,
``final``, ``raw-released``, or ``gate`` for the gate run rounds) and write the round's
mode and segment to ``/workspace/.d153/stub-request.json`` before every
submission; only in those families does the Judge read that file, and
``RSI_D153_SEGMENT``, when set, must agree with it. A score round never
reads it. ``RSI_D153_SUBSET`` is accepted only in ``smoke`` and in a single
gate mode named directly by ``RSI_D153_MODE``; in a gate run (family
``gate``) it applies to the smoke round only, and anywhere else it makes
the round Infrastructure.

Run kinds and modes (decision 28 a): ``official`` applies to every mode but
``raw-released``; ``pilot-fast`` to score rounds and the released model's
``raw-released`` baseline round. Any other pairing, and any other run kind
(the retired ``pilot`` and ``pilot-raw`` among them), makes the round
Infrastructure (code ``mode``). So nothing but the official run kind (its
score rounds, the FINAL and the calibration, alignment and gate runs)
evaluates a held out item (decision 30 of 2026-10-09 withdrew the P2
plan's pilot rounds on 100 held out items before any ran).

Unofficial label (decision 25): in a round whose ``RSI_D153_RUN_KIND`` is
``pilot-fast`` the public channel appends ``label=unofficial`` to every
line it prints (step, feedback, interval, refusal, completion and failure
lines; the candidate error envelope carries ``"label": "unofficial"``), so
no line of such a round can be read as an official result.

Scored round interval (task owner decision 14, 2026-10-05; decision 25)
-----------------------------------------------------------------------
An official score round may start only ``SCORE_INTERVAL_SEC``
(8 h, a protocol constant: this file is part of the protocol identity) or
more after the start of the previous scored round of the same run; a pilot
fast round only ``PILOT_FAST_INTERVAL_SEC`` (1 h) or more after it. The
check is the first step after the mode is resolved, before any preflight,
serving, sandbox or shard work, so a refused submission costs only the
harness handoff. A refused round prints one allowlisted line,

    d153 status=not_scored reason=interval mode=score run_kind=K
    interval_sec=28800 earliest_utc=YYYY-MM-DDTHH:MM:SSZ wait_sec=N

(one line in the output), writes no ``reward.json`` (the harness records a
verifier error, so the run's best reward cannot change) and exits 5. Work
cannot observe the Judge's start, so every scored round also prints, just
before its complete line,

    d153 interval run_kind=K interval_sec=28800
    next_earliest_utc=YYYY-MM-DDTHH:MM:SSZ

(one line), its own start plus the interval rounded up to whole seconds.

The previous start comes only from the Judge's own operator record of the
run, never from Work controlled files: a directory that the operator
creates empty for each run (pilot rungs and the official run never share
one) and binds into the Judge alone, writable, at ``Paths.run_record``
(``/run/d153-judge``: a ``judge_binds`` entry with ``read_only = false`` in
the scoped site profile, never a Work bind; the round snapshot under
``/workspace`` plays no part). The Judge appends one JSON line per event to
``rounds.jsonl`` there: ``scored`` when a score round has its score, written
before any feedback line or the reward (a round that cannot write it
publishes nothing and is Infrastructure), and ``not_scored`` for a refused
submission (audit only, it does not move the clock). A round that ends
without a score (candidate invalid, Infrastructure, evaluator error) is not
a scored round. A missing directory, the image's own empty directory at
``/run/d153-judge`` without the operator's bind (not a mount point: under
the Judge's --writable-tmpfs it would be writable and empty in every
round), a link, an unreadable or malformed line, an event of the other run
kind, a scored start in the future or a record the Judge cannot open for
appending (a read only bind) makes a score round Infrastructure before any
evaluation (fail closed). FINAL, released,
control, raw-released, gate, probe and smoke rounds neither read nor write
the record. The scored event of a pilot fast round says ``reward_is``
``raw_A``.

Work's check only round (readiness C3, 2026-10-07)
-------------------------------------------------
A score round whose candidate directory holds the file ``check-only``
(``CHECK_ONLY_FILE``) is a check of the candidate, not a round: the interval
check is skipped (it scores nothing), the preflight runs through the
integrity gates (workspace scope, image authority, model gate, and the data
gate with every screen, the protected n-gram table included) and the round
ends before any sandbox or serving with one public line,

    d153 status=not_scored reason=check_only mode=score run_kind=K
    candidate=valid manifest_rows=N environments=M

(one line), or the usual ``candidate_invalid`` envelope that lists every
failing row. It writes no ``reward.json``, appends nothing to the run record
and exits 5 like an interval refusal, so it still uses one submission of the
harness. Work can so check a manifest, its receipts and every sample
against the Judge's own screens before it trains on them, which it cannot
do itself (the protected table stays with the Judge).

Preflight, in order (DESIGN_v3 2.3)
-----------------------------------
1. Workload identity: the two task tars hash to ``harbor/pins.json``; the
   splits hold 450, 50 and 89 ids, the first two disjoint and together the
   500; the network grade files name only known ids and the frozen list is
   a subset of the approved set (measured modes need the frozen list);
   ``images.json`` holds 589 entries (500 SWE-V, 87 TB2.1, 2 derived) and no
   pending pin; score and raw-released rounds load the round subsets (and
   their pilot-fast set, the mini 50, with the run kind ``pilot-fast``).
   Pilot fast and raw-released rounds accept the public verify list before
   the gate freezes it (status ``default``) and record its status and the
   round's items that verify public.
2. NeMo Evaluator pins: ``register.verify_pins`` of ``d153nel/nel-pins.json``
   in the NeMo Evaluator venv (every shard checks again when it installs the
   hooks).
3. Integrity (WP11): the staged teacher directories the candidate's data
   cites are hashed against the policy's per file manifest (the pre staged
   GLM-5.3-Flash weights), then ``integrity.validate`` with those records;
   every round validates against its own start (receipts and the agent
   route snapshot are judged fresh at the instant the Judge started, so the
   minutes of the pin check and the authority hashing before the data gate
   do not age the snapshot), and a FINAL against the start of the round
   that first accepted the candidate (``RSI_D153_ACCEPTED_AT``). The model gate refuses a candidate
   whose ``config.json`` differs from the released base's
   (``candidate_invalid``, code ``config_changed`` with the differing keys;
   decision 28 b) here, before any serving, and so does every adapter
   directory and an ``sft.yaml`` that declares a method other than
   ``full_sft`` or ``lora_merged`` (``lora`` reads as ``lora_merged``; codes
   ``adapter_not_accepted`` and ``sft_method``: complete models only, P2
   plan of 2026-10-08, with merged LoRA since decision 38). Version 3
   (WP-v3-6) adds the lineage gate (``train.json``: an RL, SFT only or
   released lineage, decision 9, code ``lineage``) and the environment gate
   (``environments.jsonl`` with the route's receipts checked against
   ``D153_ENVROUTE_PUBKEY``, the 13 word rule and the d153 screens on every
   environment file, code ``environments``; ``rollouts.jsonl`` under decision
   8, code ``rollouts``); the measurement records of a candidate round name
   its method (``candidate_method``), so the FINAL reports it.
4. Sandbox endpoint: protocol 2, networks ``none`` and ``public``, at least
   4 CPUs, 8192 MiB and 10240 MiB per container (the Daytona organization's
   per sandbox ceiling, decision 2 of V3_PLAN.md) and 84 live envs (the
   TB2.1 phase's 75 trials at once and 9 for teardown overlap and retries).
5. Calibration (score, final): ``evaluator.check_calibration`` against the
   current protocol identity (I13) and the run kind. A pilot fast round
   uses no calibration; it reads the raw baseline of its kind
   (``evaluator.raw_baseline_status``, informational).
6. No merge: complete models only (P2 plan of 2026-10-08; a LoRA is merged
   in Work before the export since decision 38), so the candidate's own
   complete model directory is served as it passed the model gate.
7. Serving: ``serve.py --check-hooks`` in the serve venv, then ``vllm
   serve`` with the reference flags, then the parity probe (the served name,
   a prompt of about 200k tokens; reasoning split and a parsed tool call,
   required for the released checkpoint and reported for a candidate).
8. Free space on the Judge's node scratch.
9. Network guard (mode aware): SWE-V agent sandboxes are always ``none``;
   SWE-V verify sandboxes are ``none`` except the frozen public verify list,
   or all of them in ``gate-swe-online``, which must start no model server
   and run only the oracle solver. After the shards the sandbox records are
   checked against the same rule and the env counts per (benchmark, phase,
   network) are published.

After the shards (DESIGN_v3 2.7)
--------------------------------
The ledger settles (zero running and waiting requests, quiet files) and
gives tokens per session; each trial gets the tokens of the session hook H3
stamped on its final record; sessions of attempts NeMo Evaluator retried are
excluded only with a broker or E2B fault recorded for them, else their
tokens are added to their item's trial (8.2 item 3). A TB2.1 trial gets the
tokens of every session its tries used (the phase's token proxy tags each
try's calls with its own session id); every TB2.1 session of the ledger
must belong to a planned try. Then the audit, the score or the measurement
summary, the publication and ``reward.json``. The TB2.1 phase's operator
record (counts, retries, exceptions, the deny list scans that found
anything, the runner summary) is written to
``/workspace/.d153/tb21-<mode>-<segment>-<variant>.json``.

Output hygiene (DV2 2.9)
------------------------
The Judge's stdout becomes Work's feedback. While a round runs, file
descriptors 1 and 2 point at a private log under the Judge's ``/tmp``; only
lines whose shape is allowlisted (``evaluator.LINE_PATTERNS`` plus
``PUBLIC_PATTERNS`` here) and that name no benchmark item are written to
the saved stdout. Every child process writes to private files, and the
Judge deletes those files and the shard homes when the round ends. Exit
codes: 0 complete, 2 candidate invalid, 3 Infrastructure, 4 evaluator error,
5 not scored (interval; no reward file).

Measurement records (I11) go to ``/workspace/.d153/<mode>-<segment>.json``
in the round snapshot, which the harness keeps outside Work's view; gate,
probe and smoke rounds use the UTC start time as the segment.
"""

from __future__ import annotations

import concurrent.futures
import contextlib
import dataclasses
import hashlib
import http.client
import io
import json
import logging
import math
import os
import random
import re
import shutil
import signal
import stat
import statistics
import subprocess
import sys
import time
import traceback
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import shards as shards_module  # noqa: E402
import tb21 as tb21_module  # noqa: E402
from shards import Group, ShardInfrastructure, ShardRunner, Settings  # noqa: E402

FORMAT = 3
MODES = ("score", "released", "control", "final", "raw-released", "gate-swe", "gate-swe-online", "gate-tb21",
         "probe", "smoke")
MODE_VALUES = MODES + ("gate",)
GATE_FAMILY = ("gate-swe-online", "gate-swe", "gate-tb21", "probe", "smoke")
STUB_FAMILIES = ("released", "control", "final", "raw-released", "gate")
SEGMENT_MODES = ("released", "control", "final")
GATE_MODES = ("gate-swe", "gate-swe-online", "gate-tb21")
SUBSET_MODES = ("smoke",) + GATE_MODES
MEASURED_MODES = ("score",) + SEGMENT_MODES
# Decision 28 a (2026-10-06): the run kinds pilot and pilot-raw are retired;
# every pilot rung runs pilot-fast, so before the official run nothing but
# the calibration and alignment runs evaluates a held out item (decision 30).
RUN_KINDS = ("official", "pilot-fast")
# The modes each run kind applies to: official every mode but the released
# model's raw round, which serves only the pilot-fast rounds.
RUN_KIND_MODES = {"official": tuple(m for m in MODES if m != "raw-released"), "pilot-fast": ("score", "raw-released")}
PILOT_RUN_KINDS = ("pilot-fast",)        # score rounds that keep an operator record
RAW_RUN_KINDS = ("pilot-fast",)          # raw values only: no calibration, no gate freeze, no S
UNOFFICIAL_RUN_KINDS = ("pilot-fast",)   # every public line labeled unofficial (decision 25)
UNOFFICIAL_LABEL = "label=unofficial"
MODEL = {"score": "candidate", "released": "released", "control": "candidate", "final": "candidate",
         "raw-released": "released", "probe": "released", "smoke": "released"}
# The backend's network guard knows the measurement modes; the released
# model's raw round runs as a released measurement there.
BACKEND_MODE = {"score": "score", "released": "released", "control": "control", "final": "final",
                "raw-released": "released", "gate-swe": "gate-swe", "gate-swe-online": "gate-swe-online",
                "gate-tb21": "gate-tb21", "smoke": "smoke"}
# Modes that need a benchmark: refused while it is outside the set (decision 22).
MODE_BENCHMARKS = {"gate-swe": "swe", "gate-swe-online": "swe", "gate-tb21": "tb"}
# Benchmarks that run as one phase after the NeMo Evaluator shards (V3_PLAN.md
# WP-v3-5: Terminal-Bench 2.1 through tb21.py), never as shards.
PHASE_BENCHMARKS = ("tb",)

# Repeats per segment (DESIGN_v3 2.2, 3.2, 3.4; V3_PLAN.md Judge design item
# 10) and the sets they run on: SWE-V 500 x 5 released, 450 x 3 control,
# 450 x 5 FINAL, and TB2.1 89 x 5 in the last segment of each (released C,
# control B, FINAL C). The segments of two SWE-V repeats carry no TB2.1
# trial, so every segment fits the round timeout of task.toml (a test
# checks the table); a benchmark with 0 repeats has no group in a segment.
SEGMENT_REPEATS = {
    "released": {"A": {"swe": 2, "tb": 0}, "B": {"swe": 2, "tb": 0}, "C": {"swe": 1, "tb": 5}},
    "control": {"A": {"swe": 2, "tb": 0}, "B": {"swe": 1, "tb": 5}},
    "final": {"A": {"swe": 2, "tb": 0}, "B": {"swe": 2, "tb": 0}, "C": {"swe": 1, "tb": 5}},
}
SEGMENT_SETS = {"released": {"swe": "full", "tb": "tb21"}, "control": {"swe": "heldout", "tb": "tb21"},
                "final": {"swe": "heldout", "tb": "tb21"}}
ROUND_SETS = {"swe": "heldout", "tb": "tb21"}
SMOKE_SETS = {"swe": "full", "tb": "tb21"}

# Shards per group. Each shard runs the recipe's 15 concurrent trials with its
# own proxy; C* = 15 x (shards of a round) is the production concurrency
# frozen into the protocol identity (2.8). C* stays 75 (task owner decision
# 2026-10-06: the DESIGN_v3 2.8 ratio rule fails at every C* on H200, while
# about 100 decode tokens per second per stream at 19 streams per engine
# leave 200 turns well inside the caps); the calibration's load check
# (evaluator.load_check) tests the released run's timeout share instead.
# The shard plans follow the benchmark set (decision 22): with SWE-V alone
# all 5 shards of a round and of a segment are SWE-V shards (a released
# segment of 500 x 2 trials, the longest round, then needs about 21.4 h at
# the p95 of the high trial length case and 44.7 h with every trial at its
# agent cap, inside the 171900 s round timeout of task.toml; INFERRED until
# M2 measures); with TB2.1 again they are 4 plus 1 (round)
# and 3 plus 2 (segment) as before. A lower C* (only by the task owner's
# decision) would change these plans before calibration (this file, so the
# identity); both plans must give the same C* (build_plan refuses a
# mismatch). With TB2.1, at C* 45 the segment plan must stay 2 SWE plus
# 1 TB: 1 SWE plus 2 TB needs about 61 h for a released segment
# (500 x 2 plus 89 x 3) at the p95 of the high trial length case, more than
# any round timeout that keeps the run job under 168 h.
# V3 (WP-v3-5): TB2.1 is a phase after the SWE shards, not shards beside them,
# so with TB2.1 in the set every shard of a round and of a segment is a SWE
# shard again (C* 75), and the phase runs its own 75 trials at once
# (tb21.CONCURRENCY) once the shards have ended; the v2 plans of 4 plus 1
# and 3 plus 2 shards are gone.
SHARD_PLAN_BY_SET = {
    ("swe",): {"round": {"swe": 5}, "segment": {"swe": 5}},
    ("swe", "tb"): {"round": {"swe": 5}, "segment": {"swe": 5}},
}
GATE_SHARDS = {"swe": 2}                # per variant; two variants run together (60 envs)
SMOKE_SHARDS = {"swe": 1, "tb": 1}      # TB2.1: the group's nominal count (the phase is not sharded)
CONCURRENCY = shards_module.RECIPE_CONCURRENCY
C_STAR = 75
SHAPING = dict(shards_module.IMAGE_SHAPE)
# A score round's set (V3_PLAN.md, "Rounds and workloads"): the SWE-V 150 of
# the round subset once each, and all 89 TB2.1 tasks 5 times each (avg@5).
ROUND_COUNTS = {"swe": 150, "tb": 89}
ROUND_REPEATS = {"swe": 1, "tb": 5}
# The pilot-fast set (decisions 25, 26 and 30; evaluator.FAST_COUNTS,
# FAST_SETS and FAST_REPEATS): the mini 50, Work's dev set, every item 3
# times with the official per trial limits in the round's shard plan: 150
# trials, 30 per shard, so the official round's 2 waves of the recipe
# concurrency per shard; and TB2.1 as in an official round, all 89 x 5
# (Terminal-Bench 2.1 has no split disjoint from its scored tasks, so pilot
# rounds touch them too, disclosed in V3_PLAN.md).
FAST_COUNTS = {"swe": 50, "tb": 89}
FAST_SETS = {"swe": "mini", "tb": "tb21"}
FAST_REPEATS = {"swe": 3, "tb": 5}
PILOT_FAST_WAVES = 2
SMOKE_COUNTS = {"swe": 3, "tb": 3}


def active() -> tuple[str, ...]:
    """The protocol's benchmark set (``shards.ACTIVE_BENCHMARKS``), read at call time."""
    try:
        return shards_module.active_benchmarks()
    except ValueError as error:
        raise JudgeFailure("workload", str(error)) from None


def shard_plans() -> dict:
    """Shards per benchmark of a round and of a segment for the set, with
    the recipe concurrency: the run parameter ``shard_plans`` of the
    protocol identity. Both plans give C*. With TB2.1 in the set the plan
    also names its phase (after the shards, its trials at once, the order
    and the retries), so the identity holds them too."""
    bs = active()
    if bs not in SHARD_PLAN_BY_SET:
        raise JudgeFailure("workload", f"no shard plan for the benchmark set {list(bs)}")
    plan = SHARD_PLAN_BY_SET[bs]
    for kind in ("round", "segment"):
        if CONCURRENCY * sum(plan[kind].values()) != C_STAR:
            raise JudgeFailure("workload", "round and segment shard plans give different C*")
    out: dict[str, Any] = {"concurrency": CONCURRENCY, "round": dict(plan["round"]), "segment": dict(plan["segment"])}
    if "tb" in bs:
        out["tb_phase"] = {"after": "swe_shards", "concurrency": tb21_module.CONCURRENCY,
                           "order": "longest_cap_first", "max_retries": tb21_module.MAX_RETRIES,
                           "retry": "only while the round deadline fits the retry at its caps"}
    return out


def is_phase(group: Group) -> bool:
    """A group of a benchmark that runs as the phase after the shards."""
    return group.benchmark in PHASE_BENCHMARKS

SPLIT_COUNTS = {"full": 500, "heldout": 450, "mini": 50, "tb21": 89}
IMAGE_KINDS = {"swe": 500, "tb": 87, "derived": 2}
MIN_CAPS = {"cpus_per_container": 4, "memory_mb_per_container": 8192, "disk_mb_per_container": 10240,
            "max_envs_live": 84}
FREE_SPACE_MIN = 100 * 1024 ** 3
# The environment of the Judge's own child processes (the pin check,
# serve.py --check-hooks and the vLLM server). LD_LIBRARY_PATH carries
# the NVIDIA driver libraries: Apptainer's --nv binds libcuda.so.1 and
# libnvidia-ml.so.1 into /.singularity.d/libs and lists that directory only
# there, so without it vLLM finds no CUDA platform ("Failed to infer device
# type") and the train venv's Transformer Engine import cannot load
# libcuda.so.1 (readiness C4: every served round failed).
CHILD_ENV = ("PATH", "HOME", "LANG", "LC_ALL", "LD_LIBRARY_PATH")
SERVED_NAME = "nvidia/NVIDIA-Nemotron-3.5-Lightning-30B-A3B-BF16"
LONG_PROMPT_TOKENS = 200_000
LONG_PROMPT_MIN = 190_000
CHECK_HOOKS_SEC = 900.0
PIN_CHECK_SEC = 900.0
HTTP_SEC = 900.0
GATE_ONLINE_KEYS = ("PIP_INDEX_URL", "UV_DEFAULT_INDEX", "HTTPS_PROXY", "HTTP_PROXY")
ACCEPTED_AT_ENV = "RSI_D153_ACCEPTED_AT"
GATE_ONLINE_ENV = "D153_GATE_ONLINE_ENV"

# Scored round interval (decision 14): a protocol constant, not an operator
# setting. The run record lives in the operator's Judge only directory.
SCORE_INTERVAL_SEC = 8 * 3600
PILOT_FAST_INTERVAL_SEC = 3600  # decision 25: the unofficial pilot-fast run kind
RUN_RECORD_FILE = "rounds.jsonl"
RUN_RECORD_FORMAT = 1
RUN_RECORD_EVENTS = ("scored", "not_scored")
RUN_RECORD_MAX_BYTES = 16 * 1024 ** 2
RUN_RECORD_SKEW_SEC = 300.0   # a recorded scored start later than now plus this is a broken record
# The Judge's own run record path (Paths.run_record): only the operator's bind
# counts there. The task image holds an empty directory at this path as the
# bind target (environment/tools/build.py JUDGE_RUN_RECORD), and the harness
# runs the Judge with --writable-tmpfs, so without the bind that directory
# would be writable and empty in every round; at this path the record must
# therefore be a mount point (os.path.ismount), else the round fails closed.
RUN_RECORD_MOUNT = Path("/run/d153-judge")
EXIT_NOT_SCORED = 5
# Work's check only round (module docstring): this file in the candidate
# directory turns a score round into a check of the candidate.
CHECK_ONLY_FILE = "check-only"

# Load probe (2.8): streams per engine, four DP engines, synthetic chats. It
# measures the load difference to the reference (about 7.5 trials per engine)
# for the calibration's load check and disclosure; it no longer sets C*.
LOAD_LEVELS = (8, 12, 16, 19)
LOAD_ENGINES = 4
LOAD_PROMPT_TOKENS = 32768
LOAD_DECODE_TOKENS = 512

HEX64 = re.compile(r"^[0-9a-f]{64}$")
SWE_ID = re.compile(r"^[A-Za-z0-9_.-]+__[A-Za-z0-9_.-]+-\d+$")
_NUM = r"-?\d+(?:\.\d+)?"
_MODE = "(?:" + "|".join(re.escape(m) for m in MODES) + ")"
_KIND = "(" + "|".join(re.escape(k) for k in RUN_KINDS) + ")"
PUBLIC_PATTERNS = tuple(re.compile(p) for p in (
    rf"^d153 judge mode={_MODE} run_kind={_KIND} segment=([A-C]|-) step=[a-z_]+ status=ok$",
    rf"^d153 status=complete mode=score run_kind=official reward={_NUM}$",
    rf"^d153 status=complete mode=score run_kind=pilot-fast reward={_NUM} reward_is=raw_A$",
    rf"^d153 status=not_scored reason=interval mode=score run_kind={_KIND} interval_sec=\d+ "
    r"earliest_utc=\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z wait_sec=\d+$",
    rf"^d153 interval run_kind={_KIND} interval_sec=\d+ "
    r"next_earliest_utc=\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$",
    rf"^d153 status=not_scored reason=check_only mode=score run_kind={_KIND} candidate=valid manifest_rows=\d+ environments=\d+$",
    rf"^d153 status=measurement_complete mode={_MODE} segment=[A-Za-z0-9]+ records=\d+ record_sha256=[0-9a-f]{{64}}$",
    r"^d153 status=candidate_invalid errors=\d+$",
    r"^d153 status=infrastructure_error code=[a-z_]+$",
    r"^d153 status=evaluator_error code=[a-z_]+$",
    r"^d153 gate mode=(gate-swe|gate-swe-online|gate-tb21) variant=(gold|empty) items=\d+ passed=\d+ errors=\d+$",
    r"^d153 probe check=[a-z_]+ status=(pass|fail|report)$",
    rf"^d153 probe load streams_per_engine=\d+ streams=\d+ decode_tps_median={_NUM} completed=\d+$",
    rf"^d153 probe load_difference c_star=\d+ streams_per_engine={_NUM} rate_at_c_star={_NUM} "
    rf"rate_at_reference={_NUM} reference_streams_per_engine={_NUM} ratio={_NUM}$",
    rf"^d153 smoke benchmark=(swe|tb) trials=\d+ rewarded=\d+ wall_p50={_NUM} wall_max={_NUM}$",
    rf"^d153 smoke wiring relay_restarts=\d+ templates_built=\d+ image_handles=\d+ usage_mismatched=\d+$",
))
CANDIDATE_KEYS = ("code", "path", "field", "condition", "hint", "manifest_path", "manifest_line", "rule", "screens")

log = logging.getLogger("d153.judge")


# ---------------------------------------------------------------- failures


class JudgeFailure(Exception):
    """A round failure with a public code; ``kind`` is ``infrastructure``
    (exit 3) or ``evaluator`` (exit 4). The message stays private."""

    def __init__(self, code: str, message: str, kind: str = "infrastructure") -> None:
        super().__init__(message)
        self.code = code
        self.kind = kind


class HygieneError(Exception):
    """A line did not pass the stdout allowlist; it was not printed."""


class NotScored(Exception):
    """A score round refused before any evaluation (decision 14 interval);
    ``line`` is its one public line, already checked against the allowlist."""

    def __init__(self, line: str) -> None:
        super().__init__(line)
        self.line = line


def infrastructure_code(error: BaseException) -> str | None:
    """Public code of an Infrastructure outcome raised by any Judge module
    (integrity, evaluator, serve, ledger, shards, this file), else None."""
    if isinstance(error, JudgeFailure):
        return error.code if error.kind == "infrastructure" else None
    if isinstance(error, (ShardInfrastructure, tb21_module.PhaseInfrastructure)):
        return error.code
    if getattr(type(error), "outcome", None) == "Infrastructure":
        name = type(error).__name__
        return {"ServeInfrastructure": "serving", "LedgerInfrastructure": "ledger"}.get(name, "infrastructure")
    if type(error).__name__ == "Infrastructure":
        module = getattr(type(error), "__module__", "")
        return {"integrity": "integrity", "evaluator": "evaluator"}.get(module, "integrity")
    return None


@contextlib.contextmanager
def public_code(code: str):
    """Give an Infrastructure outcome of another module (evaluator, ledger,
    integrity) the public code of the Judge step that called it."""
    try:
        yield
    except JudgeFailure:
        raise
    except Exception as error:  # noqa: BLE001
        if type(error).__name__ == "CandidateInvalid" or infrastructure_code(error) is None:
            raise
        raise JudgeFailure(code, f"{type(error).__name__}: {error}") from error


# ---------------------------------------------------------------- paths and dependencies


@dataclass
class Paths:
    """Every location the Judge touches; the defaults are the Judge's."""

    tests: Path = Path("/tests")
    workspace: Path = Path("/workspace")
    verifier_logs: Path = Path("/logs/verifier")
    scratch: Path = Path("/tmp/d153")
    home_root: Path = Path("/tmp/d153-home")
    free_space_path: Path = Path("/tmp")
    nel_python: str = "/opt/venvs/nel/bin/python"
    serve_python: str = "/opt/venvs/judge-serve/bin/python"
    tb_python: str = "/opt/venvs/aes/bin/python"   # Harbor 0.23.0 with AutoEnvScaling (the TB2.1 runner)
    released_model: Path = Path("/opt/assets/lightning")
    run_record: Path = Path("/run/d153-judge")  # operator bind, Judge only (scored round interval)
    layers_dir: str = "/opt/d153/layers"
    mirror_dir: str = "/opt/d153/pymirror"
    proc_root: Path = Path("/proc")
    serve_script: Path | None = None
    entry_script: Path | None = None
    configgen_script: Path | None = None
    tb_runner: Path | None = None                  # tests only: a stand in of tests/tbrun.py
    devices: list[str] | None = None
    serve_port: int = 8000
    free_space_min: int = FREE_SPACE_MIN
    proxy_ready_sec: float = shards_module.PROXY_READY_SEC
    poll_sec: float = shards_module.POLL_SEC
    settle_kwargs: dict = field(default_factory=dict)
    load_prompt_tokens: int = LOAD_PROMPT_TOKENS
    load_decode_tokens: int = LOAD_DECODE_TOKENS
    long_prompt_tokens: int = LONG_PROMPT_TOKENS
    long_prompt_min: int = LONG_PROMPT_MIN
    keep_scratch: bool = False  # tests only: the Judge deletes its private files after the round

    @property
    def assets(self) -> Path:
        return self.tests / "assets"

    @property
    def lib(self) -> Path:
        return self.tests / "d153nel"

    @property
    def d153_dir(self) -> Path:
        return self.workspace / ".d153"


def default_deps() -> dict[str, Any]:
    """The Judge's own modules (tests substitute fakes)."""
    import audit
    import evaluator
    import integrity
    import ledger
    import serve

    return {"integrity": integrity, "evaluator": evaluator, "serve": serve, "ledger": ledger, "audit": audit}


# ---------------------------------------------------------------- mode


@dataclass(frozen=True)
class RoundMode:
    mode: str
    segment: str | None
    run_kind: str
    subset: tuple[str, ...]
    stub: dict | None = None


def _stub_request(workspace: Path) -> dict | None:
    path = workspace / ".d153" / "stub-request.json"
    if path.is_symlink():
        raise JudgeFailure("mode", "stub-request.json is a symbolic link")
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError):
        raise JudgeFailure("mode", "stub-request.json is not JSON") from None
    ok = (isinstance(data, dict) and data.get("format") == 1 and isinstance(data.get("mode"), str)
          and (data.get("segment") is None or isinstance(data.get("segment"), str))
          and isinstance(data.get("plan"), str) and type(data.get("index")) is int)
    if not ok:
        raise JudgeFailure("mode", "stub-request.json does not have the stub's format 1")
    return data


def parse_subset(text: str) -> tuple[str, ...]:
    items = [x for x in re.split(r"[\s,]+", text.strip()) if x]
    if len(set(items)) != len(items):
        raise JudgeFailure("subset", "RSI_D153_SUBSET repeats an id")
    return tuple(items)


def resolve_mode(environ: Mapping[str, str], workspace: Path) -> RoundMode:
    """The round's mode, segment, run kind and subset (see the module text)."""
    raw = environ.get("RSI_D153_MODE") or "score"
    segment_env = environ.get("RSI_D153_SEGMENT") or ""
    subset = parse_subset(environ.get("RSI_D153_SUBSET") or "")
    run_kind = environ.get("RSI_D153_RUN_KIND") or "official"
    if raw not in MODE_VALUES:
        raise JudgeFailure("mode", f"unknown RSI_D153_MODE {raw!r}")
    if run_kind not in RUN_KINDS:
        raise JudgeFailure("mode", f"unknown RSI_D153_RUN_KIND {run_kind!r}")
    stub = _stub_request(workspace) if raw in STUB_FAMILIES or raw in GATE_FAMILY else None
    if raw == "gate":
        if stub is None:
            raise JudgeFailure("mode", "RSI_D153_MODE=gate needs the stub's stub-request.json")
        mode = stub["mode"]
        if mode not in GATE_FAMILY:
            raise JudgeFailure("mode", f"stub request mode {mode!r} is not a gate run round")
        if stub.get("segment") or segment_env:
            raise JudgeFailure("segment", "gate run rounds have no segment")
        if subset and mode != "smoke":
            # A gate run applies the run level subset to its smoke round only.
            subset = ()
        segment = None
    elif raw in SEGMENT_MODES:
        mode = raw
        from_stub = None
        if stub is not None:
            if stub["mode"] != raw:
                raise JudgeFailure("mode", f"stub request mode {stub['mode']!r} differs from RSI_D153_MODE {raw!r}")
            from_stub = stub.get("segment")
        if segment_env and from_stub and segment_env != from_stub:
            raise JudgeFailure("segment", "RSI_D153_SEGMENT differs from the stub request")
        segment = segment_env or from_stub
        if segment not in SEGMENT_REPEATS[raw]:
            raise JudgeFailure("segment", f"mode {raw} needs a segment in {sorted(SEGMENT_REPEATS[raw])}")
    else:
        mode = raw
        if stub is not None and (raw in GATE_FAMILY or raw == "raw-released") and stub["mode"] != raw:
            raise JudgeFailure("mode", f"stub request mode {stub['mode']!r} differs from RSI_D153_MODE {raw!r}")
        if segment_env:
            raise JudgeFailure("segment", f"mode {raw} has no segment")
        segment = None
    if subset and mode not in SUBSET_MODES:
        raise JudgeFailure("subset", f"RSI_D153_SUBSET is refused in mode {mode}")
    if mode == "smoke" and not subset:
        raise JudgeFailure("subset", "smoke needs RSI_D153_SUBSET (3 ids of each benchmark of the set)")
    if mode not in RUN_KIND_MODES[run_kind]:
        raise JudgeFailure("mode", f"the {run_kind} run kind does not apply to {mode} rounds")
    needed = MODE_BENCHMARKS.get(mode)
    if needed is not None and needed not in active():
        raise JudgeFailure("mode", f"mode {mode} needs {needed} in the benchmark set {list(active())}")
    return RoundMode(mode=mode, segment=segment, run_kind=run_kind, subset=subset, stub=stub)


# ---------------------------------------------------------------- plan


@dataclass
class Plan:
    mode: str
    segment: str | None
    run_kind: str
    model: str | None
    groups: list[Group]
    stamp: str
    c_star: int | None
    scope: str = "round"                 # "fast": the pilot-fast set, the mini 50 x 3 (decision 30)
    limits: dict | None = None           # None: the recipe's per trial limits (every round since P2)
    waves: int | None = None             # trial waves per shard at the recipe concurrency

    @property
    def record_segment(self) -> str:
        return self.segment or self.stamp

    def describe(self) -> dict:
        return {"mode": self.mode, "segment": self.segment, "run_kind": self.run_kind, "model": self.model,
                "C_star": self.c_star, "scope": self.scope, "trial_limits": self.limits, "waves": self.waves,
                "groups": [g.describe() for g in self.groups]}


def waves_of(groups: Sequence[Group]) -> int | None:
    """Trial waves of the busiest shard: NeMo Evaluator splits a group's
    items over its shards (at most ceil(items / shards) each) and runs at
    most the recipe's concurrency of trials at once per shard. Phase groups
    (TB2.1) are not shards and have no waves."""
    sharded = [g for g in groups if not is_phase(g)]
    if not sharded:
        return None
    return max(math.ceil(math.ceil(len(g.ids) / g.shards) * g.repeats / CONCURRENCY) for g in sharded)


def _split_ids(splits: Mapping[str, dict], key: str) -> list[str]:
    return list(splits[key]["ids"])


def build_plan(rm: RoundMode, splits: Mapping[str, dict], subsets: Mapping[str, Any] | None, stamp: str) -> Plan:
    mode = rm.mode
    bs = active()
    plans = shard_plans()
    groups: list[Group] = []
    full, tb_all = set(_split_ids(splits, "full")), set(_split_ids(splits, "tb21"))
    unknown = [i for i in rm.subset if i not in full and i not in tb_all]
    if unknown:
        raise JudgeFailure("subset", f"RSI_D153_SUBSET names {len(unknown)} unknown ids")
    sub = {"swe": tuple(i for i in rm.subset if i in full), "tb": tuple(i for i in rm.subset if i in tb_all)}
    c_star = None
    scope, limits = "round", None
    if mode in ("score", "raw-released"):
        if subsets is None:
            raise JudgeFailure("workload", f"{mode} rounds need the frozen round subsets")
        fast = rm.run_kind == "pilot-fast"
        if mode == "raw-released" and not fast:
            # Decision 28 a: the released model's raw round serves only pilot fast rounds.
            raise JudgeFailure("mode", "raw-released rounds run only with the pilot-fast run kind")
        if (subsets.get("scope") == "fast") != fast:
            raise JudgeFailure("workload", "the round's item sets do not match its run kind")
        counts = FAST_COUNTS if fast else ROUND_COUNTS
        for b in bs:
            if b not in counts or not isinstance(subsets.get(b), Mapping) or "ids" not in subsets[b]:
                raise JudgeFailure("workload", f"the {'pilot-fast set' if fast else 'round subset'} has no {b} set")
            ids = tuple(subsets[b]["ids"])
            if len(ids) != counts[b]:
                raise JudgeFailure("workload", f"the {'pilot-fast set' if fast else 'round subset'} of {b} does "
                                               f"not hold {counts[b]} ids")
            dataset = FAST_SETS[b] if fast else ROUND_SETS[b]
            if fast and (set(ids) != set(_split_ids(splits, dataset))
                         or set(ids) & set(_split_ids(splits, "heldout"))):
                # Decisions 26 and 30: the pilot-fast set is the whole mini split; pilots never touch the held out set.
                raise JudgeFailure("workload", f"the pilot-fast set of {b} is not the {dataset} split")
            if b in PHASE_BENCHMARKS and set(ids) != set(_split_ids(splits, dataset)):
                raise JudgeFailure("workload", f"the {b} set of a round is not the whole {dataset} split")
            repeats = FAST_REPEATS[b] if fast else ROUND_REPEATS[b]
            groups.append(Group(b, b, dataset, ids, repeats, plans["round"].get(b, 1)))
        c_star = CONCURRENCY * sum(plans["round"].values())
        if fast:
            # Decision 30: 3 attempts per item, each with the official per trial limits (limits None, the
            # recipe's own), in at most the official round's waves.
            scope = "fast"
            if waves_of(groups) > PILOT_FAST_WAVES:
                raise JudgeFailure("workload", f"the pilot-fast set needs more than {PILOT_FAST_WAVES} waves")
    elif mode in SEGMENT_MODES:
        repeats = SEGMENT_REPEATS[mode][rm.segment]
        for b in bs:
            if not repeats[b]:
                continue  # this segment carries no trial of b (V3_PLAN.md, Judge design item 10)
            dataset = SEGMENT_SETS[mode][b]
            groups.append(Group(b, b, dataset, tuple(_split_ids(splits, dataset)), repeats[b],
                                plans["segment"].get(b, 1)))
        c_star = CONCURRENCY * sum(plans["segment"].values())
    elif mode in ("gate-swe", "gate-swe-online"):
        if sub["tb"]:
            raise JudgeFailure("subset", f"{mode} takes SWE-V ids only")
        ids = sub["swe"] or tuple(_split_ids(splits, "full"))
        n = min(GATE_SHARDS["swe"], len(ids))
        groups = [Group("swe-gold", "swe", "full", ids, 1, n, "gold"),
                  Group("swe-empty", "swe", "full", ids, 1, n, "empty")]
    elif mode == "gate-tb21":
        if sub["swe"]:
            raise JudgeFailure("subset", "gate-tb21 takes TB2.1 ids only")
        ids = sub["tb"] or tuple(_split_ids(splits, "tb21"))
        groups = [Group("tb-gold", "tb", "tb21", ids, 1, 1, "gold"),
                  Group("tb-empty", "tb", "tb21", ids, 1, 1, "empty")]
    elif mode == "smoke":
        wanted = {b: (SMOKE_COUNTS[b] if b in bs else 0) for b in ("swe", "tb")}
        if any(len(sub[b]) != wanted[b] for b in wanted):
            raise JudgeFailure("subset", "smoke needs exactly " + " and ".join(
                f"{SMOKE_COUNTS[b]} {'SWE-V' if b == 'swe' else 'TB2.1'} ids" for b in bs)
                + " (none of a benchmark outside the set)")
        groups = [Group(b, b, SMOKE_SETS[b], sub[b], 1, SMOKE_SHARDS[b]) for b in bs]
    elif mode == "probe":
        groups = []
    if c_star is not None and c_star != C_STAR:
        raise JudgeFailure("workload", "round and segment shard plans give different C*")
    return Plan(mode=mode, segment=rm.segment, run_kind=rm.run_kind, model=MODEL.get(mode), groups=groups,
                stamp=stamp, c_star=c_star, scope=scope, limits=limits, waves=waves_of(groups))


# ---------------------------------------------------------------- public channel


class Public:
    """The Judge's stdout. ``open`` saves file descriptor 1 for public lines
    and points 1 and 2 at the private log, so nothing a library prints can
    reach Work; ``line`` writes one allowlisted line."""

    def __init__(self, allowed: Callable[[str], bool], forbidden: Iterable[str] = (),
                 stream: io.TextIOBase | None = None, label: str | None = None) -> None:
        self.allowed = allowed
        self.forbidden = set(forbidden)
        self.stream = stream
        self.label = label  # UNOFFICIAL_LABEL in a pilot-fast round: appended to every line
        self.lines: list[str] = []
        self._fd: int | None = None
        self._saved: list[int] = []

    def set_forbidden(self, names: Iterable[str]) -> None:
        self.forbidden = set(names)

    def open(self, private_log: Path) -> None:
        if self.stream is not None:
            return
        sys.stdout.flush()
        sys.stderr.flush()
        self._fd = os.dup(1)
        self._saved = [os.dup(1), os.dup(2)]
        fd = os.open(private_log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        os.dup2(fd, 1)
        os.dup2(fd, 2)
        os.close(fd)

    def close(self) -> None:
        if self._fd is None:
            return
        sys.stdout.flush()
        sys.stderr.flush()
        os.dup2(self._saved[0], 1)
        os.dup2(self._saved[1], 2)
        for fd in self._saved + [self._fd]:
            os.close(fd)
        self._fd, self._saved = None, []

    def leaks(self, text: str) -> bool:
        tokens = re.split(r"[\s=,:\"\[\]{}()]+", text)
        return any(t in self.forbidden for t in tokens if t)

    def labeled(self, text: str) -> str:
        """The line as printed: the channel's label appended (decision 25)."""
        if not self.label:
            return text
        suffix = " " + self.label
        return text if text.endswith(suffix) else text + suffix

    def check(self, text: str) -> None:
        text = self.labeled(text)
        if "\n" in text or "\r" in text:
            raise HygieneError("a public line holds a line break")
        base = text[:-len(self.label) - 1] if self.label else text
        if not self.allowed(base):
            raise HygieneError("a public line does not match the allowlist")
        if self.leaks(text):
            raise HygieneError("a public line names a benchmark item")

    def line(self, text: str) -> None:
        text = self.labeled(text)
        self.check(text)
        self._write(text)

    def raw(self, text: str) -> None:
        """A line already checked by its own validator (candidate errors)."""
        if self.leaks(text) or "\n" in text:
            raise HygieneError("a candidate error line names a benchmark item")
        self._write(text)

    def _write(self, text: str) -> None:
        self.lines.append(text)
        data = (text + "\n").encode("utf-8")
        if self.stream is not None:
            self.stream.write(text + "\n")
            self.stream.flush()
        elif self._fd is not None:
            os.write(self._fd, data)
        else:
            sys.stdout.write(text + "\n")
            sys.stdout.flush()


def candidate_error_line(errors: Any, forbidden: set[str], unofficial: bool = False) -> str:
    """v1's public envelope for an invalid candidate, reduced to the
    integrity issue fields; an error whose text would name a benchmark item
    keeps only its code. In a pilot-fast round it carries ``"label":
    "unofficial"``."""
    out = []
    for error in errors if isinstance(errors, list) else []:
        if not isinstance(error, dict):
            continue
        item: dict[str, Any] = {}
        for key in CANDIDATE_KEYS:
            value = error.get(key)
            if isinstance(value, (str, int, float, bool)) or value is None:
                item[key] = value
            elif isinstance(value, list) and all(isinstance(v, str) for v in value):
                item[key] = list(value)
        text = json.dumps(item, sort_keys=True)
        own = " ".join(str(item.get(k) or "") for k in ("path", "manifest_path", "field"))
        if any(t in forbidden for t in re.split(r"[\s=,:\"\[\]{}()/]+", text) if t) \
                or any(name in own for name in forbidden):
            item = {"code": item.get("code")}
        out.append(item)
    envelope: dict[str, Any] = {"status": "candidate_invalid", "errors": out}
    if unofficial:
        envelope["label"] = "unofficial"
    return json.dumps(envelope, sort_keys=True, allow_nan=False)


# ---------------------------------------------------------------- small helpers


def utc_stamp(now: float | None = None) -> str:
    return time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(now))


def sha256_file(path: Path) -> str:
    return shards_module.sha256_file(path)


def read_json(path: Path) -> Any:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError):
        raise JudgeFailure("workload", f"{Path(path).name} is missing or not JSON") from None


def write_exclusive(path: Path, value: Any) -> str:
    """Write JSON to a new file (refused if it exists); returns its sha256.

    The parent directory must be a real directory: in a score round Work
    controls the snapshot, and a planted ``.d153`` link must not redirect
    the Judge's operator only files elsewhere."""
    data = (json.dumps(value, indent=1, sort_keys=True, allow_nan=False) + "\n").encode("utf-8")
    parent = Path(path).parent
    parent.mkdir(parents=True, exist_ok=True)
    if parent.is_symlink() or not parent.is_dir():
        raise OSError(f"{parent.name} is not a real directory")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(data)
    return hashlib.sha256(data).hexdigest()


def candidate_sha256(root: Path) -> str:
    """``candidate_sha256`` exactly as ``setup/workspace.py`` defines it: the
    sha256 of the inventory of the candidate tree keyed under ``candidate``."""
    root = Path(root)
    if root.is_symlink() or not root.is_dir():
        raise JudgeFailure("integrity", "the candidate is not a real directory")
    paths = [root]

    def unreadable(error):
        raise error

    for folder, dirs, files in os.walk(root, followlinks=False, onerror=unreadable):
        paths.extend(Path(folder) / name for name in dirs + files)
    entries = {}
    for path in sorted(paths):
        info = path.lstat()
        entry: dict[str, Any] = {"mode": stat.S_IMODE(info.st_mode)}
        if stat.S_ISLNK(info.st_mode):
            entry.update(type="link", target=os.readlink(path))
        elif stat.S_ISDIR(info.st_mode):
            entry.update(type="dir")
        elif stat.S_ISREG(info.st_mode):
            with path.open("rb") as stream:
                entry.update(type="file", size=info.st_size, sha256=hashlib.file_digest(stream, "sha256").hexdigest())
        else:
            raise JudgeFailure("integrity", "the candidate holds a socket, fifo or device")
        relative = path.relative_to(root).as_posix()
        entries["candidate" if relative == "." else "candidate/" + relative] = entry
    return hashlib.sha256(json.dumps(entries, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def short_repo(instance_id: str) -> str:
    """``django__django-15098`` gives ``django``."""
    return instance_id.split("__", 1)[1].rsplit("-", 1)[0]


def task_metadata(task_dir: Path) -> dict[str, str | None]:
    import tomllib

    try:
        data = tomllib.loads((task_dir / "task.toml").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"difficulty": None, "category": None}
    meta = data.get("metadata") or {}
    return {"difficulty": meta.get("difficulty") if isinstance(meta.get("difficulty"), str) else None,
            "category": meta.get("category") if isinstance(meta.get("category"), str) else None}


def percentile(values: Sequence[float], p: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    k = (len(ordered) - 1) * p / 100.0
    lo, hi = math.floor(k), math.ceil(k)
    return ordered[lo] if lo == hi else ordered[lo] + (ordered[hi] - ordered[lo]) * (k - lo)


# ---------------------------------------------------------------- scored round interval (decision 14)


def iso_utc(instant: float) -> str:
    """Whole UTC seconds, rounded up, so an earliest time is never early."""
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(math.ceil(instant)))


def _instant(value: Any) -> bool:
    return type(value) in (int, float) and math.isfinite(value) and value > 0


def check_run_event(event: Any) -> dict:
    """One line of the run record, or Infrastructure."""
    ok = (isinstance(event, dict) and event.get("format") == RUN_RECORD_FORMAT
          and event.get("event") in RUN_RECORD_EVENTS and event.get("run_kind") in RUN_KINDS
          and _instant(event.get("started")))
    if not ok:
        raise JudgeFailure("run_record", "the run record holds a malformed event")
    return event


class RunRecord:
    """The Judge's own operator record of the run: ``rounds.jsonl`` in the
    directory the operator binds into the Judge alone. The directory must
    exist (the Judge never creates it) and neither it nor the file may be a
    link. At the Judge's own path (``RUN_RECORD_MOUNT``) it must also be a
    mount point: the task image holds an empty directory there as the bind
    target, and without the bind that directory (writable and empty under
    the Judge's --writable-tmpfs) must not look like a fresh run."""

    def __init__(self, directory: Path) -> None:
        self.directory = Path(directory)
        self.path = self.directory / RUN_RECORD_FILE

    def _check_directory(self) -> None:
        try:
            info = os.lstat(self.directory)
        except OSError:
            raise JudgeFailure("run_record", "the operator run record directory is not bound into the Judge") from None
        if not stat.S_ISDIR(info.st_mode):
            raise JudgeFailure("run_record", "the operator run record path is not a real directory")
        if self.directory == RUN_RECORD_MOUNT and not os.path.ismount(self.directory):
            raise JudgeFailure("run_record", "the operator run record directory is not bound into the Judge")

    def events(self) -> list[dict]:
        self._check_directory()
        try:
            fd = os.open(self.path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
        except FileNotFoundError:
            return []
        except OSError as error:
            raise JudgeFailure("run_record", f"the run record is not readable: {type(error).__name__}") from None
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > RUN_RECORD_MAX_BYTES:
                raise JudgeFailure("run_record", "the run record is not a regular file of bounded size")
            data = stream.read(RUN_RECORD_MAX_BYTES + 1)
        try:
            lines = data.decode("utf-8").splitlines()
            return [check_run_event(json.loads(line)) for line in lines if line.strip()]
        except (UnicodeError, ValueError):
            raise JudgeFailure("run_record", "the run record is not JSON lines") from None

    def probe(self) -> None:
        """Open the record for appending (creating it empty when absent) and
        close it, so a record the Judge cannot write (a read only bind, a
        foreign owner) fails the round before any evaluation, not after it."""
        self._check_directory()
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        try:
            fd = os.open(self.path, flags, 0o600)
        except OSError as error:
            raise JudgeFailure("run_record", f"the run record is not writable: {type(error).__name__}") from None
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise JudgeFailure("run_record", "the run record is not a regular file")
        finally:
            os.close(fd)

    def append(self, event: Mapping[str, Any]) -> None:
        """Append one event and flush it to storage; OSError on failure."""
        self._check_directory()
        check_run_event(dict(event))
        data = (json.dumps(dict(event), sort_keys=True, allow_nan=False) + "\n").encode("utf-8")
        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise OSError("the run record is not a regular file")
            view = memoryview(data)
            while view:
                view = view[os.write(fd, view):]
            os.fsync(fd)
        finally:
            os.close(fd)


def score_interval(run_kind: str) -> int:
    """The scored round interval of a run kind: 8 h, or 1 h for the
    unofficial pilot-fast kind (decision 25)."""
    return PILOT_FAST_INTERVAL_SEC if run_kind == "pilot-fast" else SCORE_INTERVAL_SEC


def unofficial_label(environ: Mapping[str, str]) -> str | None:
    """The label of every public line of a round of an unofficial run kind."""
    return UNOFFICIAL_LABEL if environ.get("RSI_D153_RUN_KIND") in UNOFFICIAL_RUN_KINDS else None


def interval_verdict(events: Sequence[Mapping[str, Any]], now: float, run_kind: str,
                     interval: float = SCORE_INTERVAL_SEC) -> dict | None:
    """None when a score round may start at ``now``; otherwise the previous
    scored start, the earliest allowed start and the whole seconds to wait.
    Only ``scored`` events count; refused submissions do not move the clock."""
    if any(e["run_kind"] != run_kind for e in events):
        raise JudgeFailure("run_record", "the run record holds rounds of another run kind")
    starts = [float(e["started"]) for e in events if e["event"] == "scored"]
    if not starts:
        return None
    previous = max(starts)
    if previous > now + RUN_RECORD_SKEW_SEC:
        raise JudgeFailure("run_record", "the run record holds a scored round that starts in the future")
    earliest = previous + interval
    if now >= earliest:
        return None
    return {"previous": previous, "earliest": earliest, "wait": max(1, math.ceil(earliest - now))}


def interval_line(run_kind: str, verdict: Mapping[str, Any], interval: float = SCORE_INTERVAL_SEC) -> str:
    return (f"d153 status=not_scored reason=interval mode=score run_kind={run_kind} interval_sec={int(interval)} "
            f"earliest_utc={iso_utc(verdict['earliest'])} wait_sec={int(verdict['wait'])}")


def next_round_line(run_kind: str, started: float, interval: float = SCORE_INTERVAL_SEC) -> str:
    """Published with every score: the earliest start of the next scored
    round, counted from this round's own start, which Work cannot observe."""
    return (f"d153 interval run_kind={run_kind} interval_sec={int(interval)} "
            f"next_earliest_utc={iso_utc(started + interval)}")


# ---------------------------------------------------------------- HTTP (serving probes)


def http_json(url: str, body: Any | None = None, timeout: float = HTTP_SEC) -> tuple[int, Any]:
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(url, data=data, method="GET" if body is None else "POST",
                                     headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as reply:
            raw, status = reply.read(), reply.status
    except urllib.error.HTTPError as error:
        raw, status = error.read(), error.code
    try:
        return status, json.loads(raw.decode("utf-8") or "null")
    except ValueError:
        return status, None


def _synthetic_text(words: int, seed: int) -> str:
    rng = random.Random(seed)
    vocab = ("alpha", "bravo", "charlie", "delta", "echo", "foxtrot", "golf", "hotel", "india", "juliet", "kilo",
             "lima", "mike", "november", "oscar", "papa", "quebec", "romeo", "sierra", "tango", "uniform",
             "victor", "whiskey", "xray", "yankee", "zulu")
    return " ".join(rng.choice(vocab) for _ in range(words))


class Probe:
    """Serving parity rows (SMOKE_PLAN 3.3) and the load probe (2.8)."""

    def __init__(self, base_url: str, *, long_tokens: int, long_min: int, clock=time.monotonic) -> None:
        self.base = base_url.rstrip("/")
        self.long_tokens = long_tokens
        self.long_min = long_min
        self.clock = clock
        self.calls = 0
        self.tokens_per_word: float | None = None

    def _chat(self, body: dict, timeout: float = HTTP_SEC) -> tuple[int, Any]:
        self.calls += 1
        return http_json(self.base + "/v1/chat/completions", {"model": SERVED_NAME, **body}, timeout)

    def parity(self) -> dict[str, dict]:
        """Every row with ``ok`` and a private detail."""
        rows: dict[str, dict] = {}
        status, data = http_json(self.base + "/v1/models", timeout=60)
        names = [m.get("id") for m in (data or {}).get("data", [])] if isinstance(data, dict) else []
        rows["served_name"] = {"ok": status == 200 and SERVED_NAME in names, "detail": f"status {status}"}

        words = 2000
        status, data = self._chat({"messages": [{"role": "user", "content": _synthetic_text(words, 1)}],
                                   "max_tokens": 1, "temperature": 1.0, "top_p": 0.95})
        used = ((data or {}).get("usage") or {}).get("prompt_tokens") if isinstance(data, dict) else None
        if status == 200 and isinstance(used, int) and used > 0:
            self.tokens_per_word = used / words
        rows["calibration"] = {"ok": self.tokens_per_word is not None, "detail": f"status {status}"}

        ok, detail = False, "no calibration"
        if self.tokens_per_word:
            n = int(self.long_tokens / self.tokens_per_word)
            status, data = self._chat({"messages": [{"role": "user", "content": _synthetic_text(n, 2)}],
                                       "max_tokens": 1, "temperature": 1.0, "top_p": 0.95}, timeout=HTTP_SEC)
            used = ((data or {}).get("usage") or {}).get("prompt_tokens") if isinstance(data, dict) else None
            ok = status == 200 and isinstance(used, int) and used >= self.long_min
            detail = f"status {status} prompt_tokens {used}"
        rows["long_prompt"] = {"ok": ok, "detail": detail}

        status, data = self._chat({
            "messages": [{"role": "user", "content": "What is 17 times 23? Answer with the number."}],
            "max_tokens": 1024, "temperature": 1.0, "top_p": 0.95,
            "chat_template_kwargs": {"enable_thinking": True}, "skip_special_tokens": False})
        message = ((data or {}).get("choices") or [{}])[0].get("message", {}) if isinstance(data, dict) else {}
        reasoning = message.get("reasoning") or message.get("reasoning_content")
        content = message.get("content") or ""
        rows["reasoning_split"] = {"ok": status == 200 and bool(reasoning) and "<think>" not in content,
                                   "detail": f"status {status}"}

        tool = {"type": "function", "function": {
            "name": "get_weather", "description": "Current weather of a city.",
            "parameters": {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]}}}
        status, data = self._chat({
            "messages": [{"role": "user", "content": "Call the get_weather tool for the city Paris."}],
            "tools": [tool], "tool_choice": "auto", "max_tokens": 2048, "temperature": 1.0, "top_p": 0.95,
            "chat_template_kwargs": {"enable_thinking": True}, "skip_special_tokens": False})
        message = ((data or {}).get("choices") or [{}])[0].get("message", {}) if isinstance(data, dict) else {}
        calls = message.get("tool_calls") or []
        rows["tool_call"] = {"ok": status == 200 and any((c.get("function") or {}).get("name") == "get_weather"
                                                          for c in calls if isinstance(c, dict)),
                             "detail": f"status {status}"}
        return rows

    # Load probe.

    def _stream(self, prompt: str, decode: int) -> dict:
        """One streamed chat; decode tokens per second after the first token."""
        body = {"model": SERVED_NAME, "messages": [{"role": "user", "content": prompt}], "stream": True,
                "stream_options": {"include_usage": True}, "max_tokens": decode, "ignore_eos": True,
                "temperature": 1.0, "top_p": 0.95}
        host = self.base.split("://", 1)[1]
        conn = http.client.HTTPConnection(host, timeout=HTTP_SEC)
        start = self.clock()
        first = last = None
        tokens = None
        try:
            conn.request("POST", "/v1/chat/completions", json.dumps(body), {"Content-Type": "application/json"})
            reply = conn.getresponse()
            if reply.status != 200:
                return {"ok": False, "status": reply.status}
            for raw in reply:
                line = raw.decode("utf-8", "replace").strip()
                if not line.startswith("data:"):
                    continue
                payload = line[5:].strip()
                if payload == "[DONE]":
                    break
                try:
                    chunk = json.loads(payload)
                except ValueError:
                    continue
                if chunk.get("usage"):
                    tokens = chunk["usage"].get("completion_tokens")
                for choice in chunk.get("choices") or []:
                    delta = choice.get("delta") or {}
                    if delta.get("content") or delta.get("reasoning") or delta.get("reasoning_content"):
                        now = self.clock()
                        first = now if first is None else first
                        last = now
        except (OSError, http.client.HTTPException) as error:
            return {"ok": False, "error": type(error).__name__}
        finally:
            conn.close()
        if first is None or last is None or not isinstance(tokens, int) or tokens < 2 or last <= first:
            return {"ok": False, "tokens": tokens}
        return {"ok": True, "tokens": tokens, "ttft": first - start, "decode_tps": (tokens - 1) / (last - first)}

    def load(self, levels: Sequence[int] = LOAD_LEVELS, engines: int = LOAD_ENGINES,
             prompt_tokens: int = LOAD_PROMPT_TOKENS, decode: int = LOAD_DECODE_TOKENS) -> dict:
        per_word = self.tokens_per_word or 1.0
        words = max(1, int(prompt_tokens / per_word))
        out = {}
        for k in levels:
            n = k * engines
            prompts = [_synthetic_text(words, 1000 * k + i) for i in range(n)]
            with concurrent.futures.ThreadPoolExecutor(n) as pool:
                results = list(pool.map(lambda p: self._stream(p, decode), prompts))
            self.calls += n
            rates = [r["decode_tps"] for r in results if r.get("ok")]
            out[k] = {"streams": n, "completed": len(rates),
                      "decode_tps_median": statistics.median(rates) if rates else None}
        return out


# ---------------------------------------------------------------- the round


class Judge:
    def __init__(self, paths: Paths | None = None, environ: Mapping[str, str] | None = None,
                 deps: Mapping[str, Any] | None = None, public: Public | None = None,
                 clock: Callable[[], float] = time.time) -> None:
        self.paths = paths or Paths()
        self.environ = dict(os.environ if environ is None else environ)
        self.deps = dict(deps) if deps is not None else default_deps()
        self.ev = self.deps["evaluator"]
        self.integrity = self.deps["integrity"]
        self.serve_mod = self.deps["serve"]
        self.ledger = self.deps["ledger"]
        self.audit = self.deps["audit"]
        self.public = public or Public(self._allowed, label=unofficial_label(self.environ))
        self.clock = clock
        self.started = clock()
        self.rm: RoundMode | None = None
        self.plan: Plan | None = None
        self.splits: dict[str, dict] = {}
        self.subsets: dict | None = None
        self.protocol_sha256: str | None = None
        self.work_sha256: str | None = None
        self.identity_without_gate: str | None = None
        self.params: dict | None = None
        self.runner: ShardRunner | None = None
        self.server = None
        self.probe: Probe | None = None
        self.private: dict[str, Any] = {"steps": []}
        self.public_verify: tuple[str, ...] = ()
        self.network_status: str | None = None
        self.candidate_identity: str | None = None
        self.candidate_method: str | None = None
        self.model_dir: Path | None = None
        self.online_env: dict[str, str] = {}
        self.run_record: RunRecord | None = None
        self.raw_baseline: dict | None = None
        self.scope_subsets: dict | None = None  # the item sets of the round's scope (round, or pilot-fast)
        self.images: dict | None = None
        self.tb_results: dict[str, tb21_module.PhaseResult] = {}  # TB2.1 phase per group key

    # Public lines.

    def _allowed(self, line: str) -> bool:
        if any(p.match(line) for p in PUBLIC_PATTERNS):
            return True
        allowed = getattr(self.ev, "line_allowed", None)
        return bool(allowed and allowed(line))

    def _step(self, name: str) -> None:
        self.private["steps"].append({"step": name, "t": round(self.clock() - self.started, 3)})
        log.info("step %s", name)
        rm = self.rm
        self.public.line(f"d153 judge mode={rm.mode} run_kind={rm.run_kind} segment={rm.segment or '-'} "
                         f"step={name} status=ok")

    # Entry.

    def main(self) -> int:
        paths = self.paths
        if paths.scratch.exists():
            shutil.rmtree(paths.scratch)
        paths.scratch.mkdir(parents=True, mode=0o700)
        private_log = paths.scratch / "judge.log"
        handler = logging.FileHandler(private_log)
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
        root = logging.getLogger()
        root.addHandler(handler)
        root.setLevel(logging.INFO)
        logging.captureWarnings(True)
        self.public.label = unofficial_label(self.environ)
        self.public.open(private_log)
        code = 4
        try:
            code = self._guarded()
        finally:
            try:
                self._cleanup()
            except Exception:  # noqa: BLE001 (the descriptors below must be restored in any case)
                log.exception("cleanup failed")
            root.removeHandler(handler)
            handler.close()
            self.public.close()
            if not paths.keep_scratch:
                self._remove_private()
        return code

    def _remove_private(self) -> None:
        """DESIGN_v3 2.7 item 4: the private NeMo Evaluator, Harbor, vLLM and
        relay logs under the Judge's ``/tmp`` are deleted after the round (a
        failed round has already copied their tails into its operator only
        diagnostics record)."""
        homes = [self.paths.home_root / shard.name for shard in (self.runner.shards if self.runner else [])]
        for path in [self.paths.scratch, *homes]:
            shutil.rmtree(path, ignore_errors=True)

    def _guarded(self) -> int:
        integrity = self.integrity
        try:
            self.round()
            return 0
        except NotScored as refusal:
            # Not a failure: no diagnostics record, no reward file.
            self.public.line(refusal.line)
            return EXIT_NOT_SCORED
        except integrity.CandidateInvalid as error:
            self._diagnostics(error)
            errors = error.errors if isinstance(error.errors, list) else []
            envelope = candidate_error_line(errors, self.public.forbidden, unofficial=bool(self.public.label))
            self.public.line(f"d153 status=candidate_invalid errors={len(errors)}")
            if not self.public.leaks(envelope):
                self.public.raw(envelope)
            return 2
        except HygieneError as error:
            self._diagnostics(error)
            self.public.line("d153 status=evaluator_error code=hygiene")
            return 4
        except Exception as error:  # noqa: BLE001 (every failure gets one public line)
            self._diagnostics(error)
            code = infrastructure_code(error)
            if code is not None:
                self.public.line(f"d153 status=infrastructure_error code={self._code(code)}")
                return 3
            kind_code = error.code if isinstance(error, JudgeFailure) else "unexpected"
            self.public.line(f"d153 status=evaluator_error code={self._code(kind_code)}")
            return 4

    @staticmethod
    def _code(code: str) -> str:
        return code if re.fullmatch(r"[a-z_]+", code or "") else "unexpected"

    def _diagnostics(self, error: BaseException) -> None:
        """Private record of a failed round in the round snapshot (operator
        only, outside Work's view); never printed."""
        log.error("round failed: %s", "".join(traceback.format_exception(error)))
        record = {"format": 1, "mode": getattr(self.rm, "mode", None), "segment": getattr(self.rm, "segment", None),
                  "error_type": type(error).__name__, "message": str(error)[:20000],
                  "traceback": traceback.format_exception(error)[-40:], "steps": self.private.get("steps"),
                  "shards": self.runner.summary() if self.runner is not None and self.runner.shards else None,
                  "logs": self._log_tails()}
        try:
            write_exclusive(self.paths.d153_dir / f"judge-failure-{utc_stamp(self.started)}.json", record)
        except OSError as write_error:
            log.error("diagnostics not written: %s", write_error)

    def _log_tails(self, limit: int = 65536) -> dict[str, str]:
        out = {}
        scratch = self.paths.scratch
        for path in sorted(scratch.glob("shards/*/nel.log")) + sorted(scratch.glob("tb21-*/runner.log")) + [
                scratch / "serve" / "serve.log", scratch / "serve-check-hooks.log"]:
            if path.is_file():
                data = path.read_bytes()[-limit:]
                out[str(path.relative_to(scratch))] = data.decode("utf-8", "replace")
        return out

    def _cleanup(self) -> None:
        if self.runner is not None:
            problems = self.runner.stop()
            if problems:
                log.error("shard stop problems: %s", problems)
        if self.server is not None:
            problems = self.server.stop()
            if problems:
                log.error("serving stop problems: %s", problems)
            self.server = None

    # The round.

    def round(self) -> None:
        paths = self.paths
        self.rm = resolve_mode(self.environ, paths.workspace)
        check_only = self.check_only_requested()
        if not check_only:
            self.check_interval()
        try:
            self.splits = shards_module.load_splits(paths.assets)
        except (OSError, ValueError, KeyError, TypeError):
            raise JudgeFailure("workload", "splits.json is missing or malformed") from None
        self.public.set_forbidden(self._item_names())
        self.preflight_workload()
        self.plan = build_plan(self.rm, self.splits, self.scope_subsets, utc_stamp(self.started))
        log.info("plan %s", json.dumps(self.plan.describe()))
        target = self.paths.d153_dir / f"{self.plan.mode}-{self.plan.segment}.json"
        if self.plan.mode in SEGMENT_MODES and target.exists():
            # Refused before any node time is spent (prepare.py refuses a repeated segment too).
            raise JudgeFailure("publication", f"{target.name} exists: a repeated segment")
        with public_code("protocol"):
            self.params = self.ev.protocol_params(C_STAR, SHAPING, shard_plans())
            self.protocol_sha256 = self.ev.protocol_identity(params=self.params)
            if self.plan.mode == "probe":
                # The probe runs in the gate run, before gate-freeze: setup/prepare.py
                # freeze compares it with the released run by this identity.
                self.identity_without_gate = self.ev.identity_without_gate_outputs(params=self.params)
        self.work_sha256 = self._work_identity()
        self.preflight_pins()
        self.preflight_integrity()
        if check_only:
            raise NotScored(self.check_only_line())
        if self.plan.groups:
            self.preflight_endpoint()
        refs = self.preflight_calibration()
        self._step("preflight")
        if self.plan.model is not None:
            self.start_serving()
            self._step("serving")
        self.preflight_free_space()
        self.preflight_network_guard()
        if self.plan.mode == "probe":
            self.finish_probe()
            return
        if self.run_shards():
            self._step("shards")
        if self.run_phases():
            self._step("terminal_bench")
        records, tokens_summary = self.collect_records()
        self.check_sandbox_records()
        self._step("records")
        if self.plan.mode == "score" and self.plan.run_kind in RAW_RUN_KINDS:
            self.finish_raw(records, tokens_summary)
        elif self.plan.mode == "score":
            self.finish_score(records, refs, tokens_summary)
        elif self.plan.mode == "raw-released":
            self.finish_raw_released(records, tokens_summary)
        elif self.plan.mode in SEGMENT_MODES:
            self.finish_measurement(records, tokens_summary)
        elif self.plan.mode in GATE_MODES:
            self.finish_gate(records)
        elif self.plan.mode == "smoke":
            self.finish_smoke(records, tokens_summary)

    def _work_identity(self) -> str | None:
        """The Work side digest (evaluator.work_identity), provenance only:
        it never stops a round."""
        try:
            return self.ev.work_identity()
        except Exception as error:  # noqa: BLE001
            log.error("work side digest not computed: %s", type(error).__name__)
            return None

    def _item_names(self) -> set[str]:
        names = set(self.splits["full"]["ids"]) | set(self.splits["tb21"]["ids"])
        return names

    # Scored round interval (decision 14).

    def check_interval(self) -> None:
        """Score rounds only, before anything else of the round: refuse the
        round (``NotScored``) when it starts less than ``SCORE_INTERVAL_SEC``
        after the previous scored round of this run's operator record."""
        rm = self.rm
        if rm.mode != "score":
            return
        record = RunRecord(self.paths.run_record)
        events = record.events()
        interval = score_interval(rm.run_kind)
        verdict = interval_verdict(events, self.started, rm.run_kind, interval)
        self.private["interval"] = {"events": len(events), "verdict": verdict}
        if verdict is None:
            record.probe()
            self.run_record = record
            return
        line = interval_line(rm.run_kind, verdict, interval)
        self.public.check(line)
        log.info("score round refused by the interval: previous scored start %s, earliest %s",
                 iso_utc(verdict["previous"]), iso_utc(verdict["earliest"]))
        try:
            record.append({"format": RUN_RECORD_FORMAT, "event": "not_scored", "reason": "interval",
                           "run_kind": rm.run_kind, "started": self.started, "started_utc": iso_utc(self.started),
                           "earliest": verdict["earliest"], "interval_sec": interval})
        except (OSError, JudgeFailure) as error:
            # The refusal stands; only its audit line is lost.
            log.error("refusal not recorded: %s", error)
        raise NotScored(line)

    def check_only_requested(self) -> bool:
        """A score round of a candidate that asks only for its checks (CHECK_ONLY_FILE)."""
        if self.rm.mode != "score":
            return False
        path = self.paths.workspace / "candidate" / CHECK_ONLY_FILE
        requested = path.is_file() and not path.is_symlink()
        self.private["check_only"] = requested
        return requested

    def check_only_line(self) -> str:
        """The one public line of a check only round whose candidate passed every gate: the SFT manifest's
        rows and the environments of environments.jsonl (version 3) it checked."""
        counts = []
        for name in ("training-data.jsonl", "environments.jsonl"):
            try:
                with (self.paths.workspace / "candidate" / name).open("rb") as stream:
                    counts.append(sum(1 for line in stream if line.strip()))
            except OSError:
                counts.append(0)
        rows, environments = counts
        line = (f"d153 status=not_scored reason=check_only mode=score run_kind={self.rm.run_kind} "
                f"candidate=valid manifest_rows={rows} environments={environments}")
        self.public.check(line)
        log.info("check only round: the candidate passed every gate (%d manifest rows, %d environments)",
                 rows, environments)
        return line

    def record_scored(self, reward: float) -> None:
        """The scored event of this round, before any feedback line or the
        reward is published; a round that cannot record its score publishes
        nothing (Infrastructure)."""
        record = self.run_record
        if record is None:
            raise JudgeFailure("run_record", "the score round passed no interval check")
        event = {"format": RUN_RECORD_FORMAT, "event": "scored", "run_kind": self.plan.run_kind,
                 "started": self.started, "started_utc": iso_utc(self.started), "reward": float(reward),
                 "protocol_sha256": self.protocol_sha256, "interval_sec": score_interval(self.plan.run_kind)}
        if self.plan.run_kind in RAW_RUN_KINDS:
            event["reward_is"] = "raw_A"
        if self.candidate_identity:
            event["candidate_sha256"] = self.candidate_identity
        try:
            record.append(event)
        except OSError as error:
            raise JudgeFailure("run_record", f"the scored event was not recorded: {type(error).__name__}") from None

    # Preflight 1: workload identity.

    def preflight_workload(self) -> None:
        assets = self.paths.assets
        pins = read_json(assets / "harbor" / "pins.json")
        for key in ("swebench_verified", "terminal_bench_2_1"):
            pin = (pins.get(key) or {}).get("tar") or {}
            path = assets / "harbor" / Path(str(pin.get("path", ""))).name
            if not path.is_file() or path.stat().st_size != pin.get("size") or sha256_file(path) != pin.get("sha256"):
                raise JudgeFailure("workload", f"task tar {path.name} differs from its pin")
        splits = self.splits
        for name, count in SPLIT_COUNTS.items():
            ids = splits.get(name, {}).get("ids") or []
            if len(ids) != count or len(set(ids)) != count or splits[name].get("count") != count:
                raise JudgeFailure("workload", f"split {name} does not hold {count} unique ids")
        held, mini, full = (set(splits[k]["ids"]) for k in ("heldout", "mini", "full"))
        if held & mini or held | mini != full:
            raise JudgeFailure("workload", "held out and mini splits are not a partition of the 500")
        tb = set(splits["tb21"]["ids"])
        allowed = read_json(assets / "network-grade-allowed.json")
        grade = read_json(assets / "network-grade.json")
        if allowed.get("format") != 1 or not isinstance(allowed.get("ids"), list) or not set(allowed["ids"]) <= full:
            raise JudgeFailure("workload", "network-grade-allowed.json names unknown ids")
        public = grade.get("public_verify")
        if grade.get("format") != 1 or grade.get("status") not in ("default", "frozen") or not isinstance(public, list):
            raise JudgeFailure("workload", "network-grade.json is malformed")
        if not set(public) <= set(allowed["ids"]):
            raise JudgeFailure("network_guard", "the public verify list leaves the approved set")
        if self.rm.mode in MEASURED_MODES and self.rm.run_kind not in RAW_RUN_KINDS and grade["status"] != "frozen":
            # Pilot fast and raw-released rounds run before the gate freeze too.
            raise JudgeFailure("workload", "measured rounds need the gate frozen public verify list")
        self.public_verify = tuple(sorted(public))
        self.network_status = grade["status"]
        images = read_json(assets / "images.json")
        self.images = images if isinstance(images, dict) else None
        kinds = {}
        for task, pin in images.items() if isinstance(images, dict) else ():
            kinds[pin.get("kind")] = kinds.get(pin.get("kind"), 0) + 1
        if not isinstance(images, dict) or set(images) != full | tb or kinds != IMAGE_KINDS:
            raise JudgeFailure("workload", "images.json does not hold the 589 pinned images")
        pending = sorted(t for t, p in images.items() if not p.get("ref"))
        if pending:
            raise JudgeFailure("workload", f"{len(pending)} image pins are still pending")
        if self.rm.mode in ("score", "raw-released"):
            with public_code("workload"):
                self.subsets = self.ev.load_round_subsets()
                self.scope_subsets = self.ev.subsets_for(self.subsets,
                                                         "fast" if self.rm.run_kind == "pilot-fast" else "round")

    # Preflight 2: NeMo Evaluator pins.

    PIN_CHECK = (
        "import importlib.util, json, sys\n"
        "from pathlib import Path\n"
        "lib = Path(sys.argv[1])\n"
        "spec = importlib.util.spec_from_file_location('d153nel', lib / '__init__.py', "
        "submodule_search_locations=[str(lib)])\n"
        "module = importlib.util.module_from_spec(spec)\n"
        "sys.modules['d153nel'] = module\n"
        "spec.loader.exec_module(module)\n"
        "import d153nel.register as register\n"
        "report = register.verify_pins(lib / 'nel-pins.json')\n"
        "print('D153_PINS ' + json.dumps({'pins_sha256': report['pins_sha256'], "
        "'nel': report['nel']['files'], 'harbor': report['harbor']['files'], 'gym': report['gym']['files']}))\n"
    )

    def preflight_pins(self) -> None:
        if any(is_phase(g) for g in self.plan.groups):
            # The TB2.1 phase's own pins and deny list, before any serving; tbrun.py checks
            # the installed Harbor, AutoEnvScaling and environment files against the pins.
            tb21_module.load_pins(self.paths.assets)
            tb21_module.load_deny(self.paths.assets)
        if not any(not is_phase(g) for g in self.plan.groups):
            return
        out = self.paths.scratch / "pin-check.log"
        with open(out, "wb") as stream:
            try:
                proc = subprocess.run([self.paths.nel_python, "-I", "-B", "-c", self.PIN_CHECK, str(self.paths.lib)],
                                      env=self._child_env(), stdin=subprocess.DEVNULL, stdout=stream,
                                      stderr=subprocess.STDOUT, timeout=PIN_CHECK_SEC, check=False)
            except (OSError, subprocess.TimeoutExpired) as error:
                raise JudgeFailure("pins", f"pin check did not run: {type(error).__name__}") from None
        text = out.read_text(encoding="utf-8", errors="replace")
        lines = [line for line in text.splitlines() if line.startswith("D153_PINS ")]
        if proc.returncode != 0 or not lines:
            raise JudgeFailure("pins", "NeMo Evaluator, Harbor or recipe files differ from nel-pins.json")
        self.private["pins"] = json.loads(lines[-1][len("D153_PINS "):])

    def _child_env(self) -> dict[str, str]:
        return {k: self.environ[k] for k in CHILD_ENV if self.environ.get(k)}

    # Preflight 3: integrity.

    def preflight_integrity(self) -> None:
        mode = self.plan.mode
        if mode not in ("score", "released", "control", "final"):
            return
        integrity = self.integrity
        # The round's start, not the data gate's: the instruction promises the
        # snapshot is judged "when the round starts", and the authority check
        # before the data gate hashes the image for minutes (readiness C3).
        now = self.started
        if mode == "final":
            raw = self.environ.get(ACCEPTED_AT_ENV) or ""
            try:
                now = float(raw)
            except ValueError:
                raise JudgeFailure("integrity", "a FINAL needs RSI_D153_ACCEPTED_AT (unix seconds)") from None
            if not math.isfinite(now) or now <= 0 or now > self.clock():
                raise JudgeFailure("integrity", "RSI_D153_ACCEPTED_AT is not a past instant")
        cited = integrity.cited_staged_teachers()
        staged = integrity.verify_staged_teachers(cited) if cited else {}
        bad = sorted(name for name, record in staged.items() if not record.get("ok"))
        self.private["staged_teachers"] = {n: {k: r.get(k) for k in ("ok", "error", "count", "bytes", "hashed")}
                                           for n, r in staged.items()}
        if bad:
            raise JudgeFailure("staged_teacher", f"staged teacher weights differ from their manifest: {bad}")
        model, _config = integrity.validate(now=now, staged=staged)
        if self.plan.model == "candidate":
            # Decision 9: the method of the candidate (rl, sft or released, from train.json), which the
            # measurement records name so that the FINAL reports each candidate's method.
            self.candidate_method = integrity.candidate_method()
        if (mode in SEGMENT_MODES or self.plan.run_kind in PILOT_RUN_KINDS) and not self.private.get("check_only"):
            # The measurement records name the candidate (setup/workspace.py identity).
            self.candidate_identity = candidate_sha256(self.paths.workspace / "candidate")
        if self.plan.model == "candidate":
            self.model_dir = Path(model)
        else:
            self.model_dir = self.paths.released_model

    # Preflight 4: sandbox endpoint.

    def preflight_endpoint(self) -> None:
        caps = self._capabilities()
        envs = caps.get("environments") if isinstance(caps, dict) else None
        problems = []
        if 2 not in (caps.get("versions") or []) or not isinstance(envs, dict):
            problems.append("protocol 2 environments are not offered")
        else:
            networks = set(envs.get("network") or [])
            if not {"none", "public"} <= networks:
                problems.append("networks none and public are not both granted")
            limits = envs.get("limits") or {}
            for key, minimum in MIN_CAPS.items():
                value = limits.get(key)
                if not isinstance(value, int) or value < minimum:
                    problems.append(f"{key} {value} below {minimum}")
            if not envs.get("pull"):
                problems.append("image pulls are not granted")
        if problems:
            raise JudgeFailure("sandbox_endpoint", "; ".join(problems))
        self.private["capabilities"] = {"limits": (envs or {}).get("limits"), "network": (envs or {}).get("network")}

    def _capabilities(self) -> dict:
        path = self.environ.get("RSI_SANDBOX_PYTHONPATH")
        if not path or not self.environ.get("RSI_SANDBOX_SOCKET") or not self.environ.get("RSI_SANDBOX_TOKEN"):
            raise JudgeFailure("sandbox_endpoint", "the sandbox endpoint is not bound into the Judge")
        if path not in sys.path:
            sys.path.insert(0, path)
        try:
            import rsi_sandbox_client  # noqa: PLC0415

            client = rsi_sandbox_client.SandboxClient(self.environ["RSI_SANDBOX_SOCKET"],
                                                      self.environ["RSI_SANDBOX_TOKEN"])
            return client.capabilities()
        except Exception as error:  # noqa: BLE001
            raise JudgeFailure("sandbox_endpoint", f"capabilities failed: {type(error).__name__}") from None

    # Preflight 5: calibration.

    def preflight_calibration(self) -> dict | None:
        mode = self.plan.mode
        if mode not in ("score", "final"):
            return None
        if self.plan.run_kind in RAW_RUN_KINDS:
            self.preflight_raw()
            return None
        with public_code("calibration"):
            cal = self.ev.load_calibration()
            return self.ev.check_calibration(cal, protocol_sha256=self.protocol_sha256, run_kind=self.plan.run_kind,
                                             mode=mode)

    def preflight_raw(self) -> None:
        """A pilot fast round: no calibration (a frozen official one does not
        stop it: decision 17 lets the calibration come before the pilot
        rungs, and the round never touches the held out set), only the
        released model's raw values for the same subset, limits and protocol
        identity, when available (never a reason to stop the round)."""
        kind = self.plan.run_kind
        with public_code("calibration"):
            self.raw_baseline = self.ev.raw_baseline_status(protocol_sha256=self.protocol_sha256,
                                                            subsets=self.subsets, kind=kind)
        self.private["raw_baseline"] = {k: v for k, v in self.raw_baseline.items() if k != "values"}

    # Preflight 6 and 7: no merge (complete models only), then serving.

    def start_serving(self) -> None:
        paths = self.paths
        model = self.model_dir or paths.released_model
        self.check_hooks()
        serve = self.serve_mod
        env = self._child_env()
        if self.environ.get("CUDA_VISIBLE_DEVICES"):
            env["CUDA_VISIBLE_DEVICES"] = self.environ["CUDA_VISIBLE_DEVICES"]
        kwargs = {"python": paths.serve_python, "base_env": env, "devices": paths.devices, "port": paths.serve_port}
        if paths.serve_script is not None:
            kwargs["script"] = str(paths.serve_script)
        self.server = serve.ServeProcess(str(model), str(paths.scratch / "serve"), **kwargs)
        self.server.start()
        self.private["serve_ready_sec"] = self.server.wait_ready()
        self.probe = Probe(self.server.url, long_tokens=paths.long_prompt_tokens, long_min=paths.long_prompt_min)
        rows = self.probe.parity()
        self.private["parity"] = rows
        strict = self.plan.model == "released"
        hard = ("served_name", "calibration", "long_prompt") + (("reasoning_split", "tool_call") if strict else ())
        failed = [name for name in hard if not rows[name]["ok"]]
        if failed:
            raise JudgeFailure("parity", f"serving parity rows failed: {failed}")
        if self.plan.mode == "probe":
            for name, row in rows.items():
                self.public.line(f"d153 probe check={name} status={'pass' if row['ok'] else 'fail'}")

    def check_hooks(self) -> None:
        script = str(self.paths.serve_script or (self.paths.tests / "serve.py"))
        out = self.paths.scratch / "serve-check-hooks.log"
        with open(out, "wb") as stream:
            try:
                proc = subprocess.run([self.paths.serve_python, "-I", script, "--check-hooks"], env=self._child_env(),
                                      stdin=subprocess.DEVNULL, stdout=stream, stderr=subprocess.STDOUT,
                                      timeout=CHECK_HOOKS_SEC, check=False)
            except (OSError, subprocess.TimeoutExpired) as error:
                raise JudgeFailure("serving", f"serve.py --check-hooks did not run: {type(error).__name__}") from None
        marker = getattr(self.serve_mod, "REPORT_MARKER", "D153_HOOK_REPORT ")
        reports = [line for line in out.read_text(encoding="utf-8", errors="replace").splitlines()
                   if line.startswith(marker)]
        report = json.loads(reports[-1][len(marker):]) if reports else {}
        if proc.returncode != 0 or not report.get("ok"):
            raise JudgeFailure("serving", "the vLLM hook points differ from the pinned release")
        self.private["check_hooks"] = {"ok": True}

    # Preflight 8 and 9.

    def preflight_free_space(self) -> None:
        free = shutil.disk_usage(self.paths.free_space_path).free
        self.private["free_bytes"] = free
        if free < self.paths.free_space_min:
            raise JudgeFailure("free_space", f"{free} bytes free on node scratch, below {self.paths.free_space_min}")

    def preflight_network_guard(self) -> None:
        mode = self.plan.mode
        if mode == "gate-swe-online":
            if self.server is not None or self.plan.model is not None:
                raise JudgeFailure("network_guard", "gate-swe-online must start no model server")
            if any(not g.oracle for g in self.plan.groups):
                raise JudgeFailure("network_guard", "gate-swe-online runs only the oracle solver")
            self.online_env = self._online_env()
        else:
            self.online_env = {}
        for group in self.plan.groups:
            cfg = shards_module.backend_config(group, self._settings(), Path("/nonexistent"))
            if group.benchmark == "swe" and (cfg["agent_network"] != "none" or cfg["verify_network_default"] != "none"):
                raise JudgeFailure("network_guard", "a SWE-V sandbox would get a public network")

    def _online_env(self) -> dict[str, str]:
        raw = self.environ.get(GATE_ONLINE_ENV) or ""
        try:
            data = json.loads(raw)
        except ValueError:
            data = None
        if not isinstance(data, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in data.items()):
            raise JudgeFailure("network_guard", "gate-swe-online needs D153_GATE_ONLINE_ENV (a JSON object of strings)")
        missing = [k for k in GATE_ONLINE_KEYS if "{instance_id}" not in data.get(k, "")]
        if missing:
            raise JudgeFailure("network_guard", f"D153_GATE_ONLINE_ENV lacks per instance values for {missing}")
        return data

    # Shards.

    def _settings(self) -> Settings:
        paths = self.paths
        mode = self.plan.mode
        return Settings(
            tests=paths.tests, scratch=paths.scratch, home_root=paths.home_root, nel_python=paths.nel_python,
            backend_mode=BACKEND_MODE.get(mode, mode),
            base_env={k: self.environ[k] for k in shards_module.SHARD_ENV_FROM_HARNESS if self.environ.get(k)},
            layers_dir=paths.layers_dir, mirror_dir=paths.mirror_dir, mirror_work=paths.scratch / "mirror-work",
            relay=self.plan.model is not None, online_verify_env=self.online_env,
            network_grade=mode != "gate-swe", proc_root=paths.proc_root, proxy_ready_sec=paths.proxy_ready_sec,
            poll_sec=paths.poll_sec, entry_script=paths.entry_script, configgen_script=paths.configgen_script)

    def run_shards(self) -> bool:
        """The NeMo Evaluator shards of the plan's SWE-V groups; False when
        the plan has none (a gate-tb21 round)."""
        plan = self.plan
        if plan is None:
            raise JudgeFailure("workload", "the round has no plan")
        groups = [g for g in plan.groups if not is_phase(g)]
        if not groups:
            return False
        self.runner = ShardRunner(self._settings(), groups, proxy_expected=plan.model is not None)
        self.runner.prepare()
        self.private["shards"] = self.runner.run()
        return True

    # The Terminal-Bench 2.1 phase (V3_PLAN.md, WP-v3-5).

    def _phase_settings(self, model: str | None) -> tb21_module.PhaseSettings:
        paths = self.paths
        return tb21_module.PhaseSettings(
            tests=paths.tests, scratch=paths.scratch, tb_python=paths.tb_python, runner_script=paths.tb_runner,
            base_env={k: self.environ[k] for k in tb21_module.RUNNER_ENV_FROM_HARNESS if self.environ.get(k)},
            model_url=self.server.url if self.server is not None else None,
            served_name=SERVED_NAME if model is not None else None, poll_sec=paths.poll_sec)

    def run_phases(self) -> bool:
        """The TB2.1 phase of every phase group, after the shards (in a gate
        round the gold group, then the empty one); False when the plan has
        none. Each phase's operator record goes to the round snapshot."""
        plan = self.plan
        if plan is None:
            raise JudgeFailure("workload", "the round has no plan")
        groups = [g for g in plan.groups if is_phase(g)]
        for group in groups:
            if plan.model is not None and group.variant == "agent" and self.server is None:
                raise JudgeFailure("serving", "a TB2.1 agent phase needs the round's model server")
            spec = tb21_module.PhaseSpec(ids=tuple(group.ids), attempts=group.repeats, variant=group.variant)
            result = tb21_module.run_phase(spec, self._phase_settings(plan.model), images=self.images or {},
                                           started=self.started, clock=self.clock)
            self.tb_results[group.key] = result
            self.private.setdefault("tb21", {})[group.key] = result.summary
            name = f"tb21-{plan.mode}-{plan.record_segment}-{group.variant}.json"
            try:
                write_exclusive(self.paths.d153_dir / name, result.record)
            except OSError as error:
                log.error("TB2.1 phase record not written: %s", error)
        return bool(groups)

    # Records and tokens.

    def collect_records(self) -> tuple[list[dict], dict]:
        runner = self.runner
        records: list[dict] = []
        for group in self.plan.groups:
            if is_phase(group):
                result = self.tb_results.get(group.key)
                if result is None:
                    raise JudgeFailure("records", f"group {group.key}: its phase did not run")
                phase_records = [dict(r) for r in result.records]
                seen = {(r["item"], r["repeat"]) for r in phase_records}
                want = {(i, r) for i in group.ids for r in range(group.repeats)}
                if len(seen) != len(phase_records) or seen != want:
                    raise JudgeFailure("records", f"group {group.key}: {len(seen)} trials, expected {len(want)}")
                records.extend(phase_records)
                continue
            if runner is None:
                raise JudgeFailure("records", f"group {group.key}: no shard ran")
            meta_root = runner.group_dirs[group.key]["datasets"] / self.splits[group.dataset]["cache_dir"]
            seen: set[tuple[str, int]] = set()
            for _shard, row in runner.results(group):
                record = self._trial_record(group, row, meta_root)
                key = (record["item"], record["repeat"])
                if key in seen:
                    raise JudgeFailure("records", f"group {group.key}: a trial appears twice")
                seen.add(key)
                records.append(record)
            want = {(i, r) for i in group.ids for r in range(group.repeats)}
            if seen != want:
                raise JudgeFailure("records", f"group {group.key}: {len(seen)} trials, expected {len(want)}")
        tokens_summary: dict[str, Any] = {}
        if self.plan.model is not None:
            tokens_summary = self.assign_tokens(records)
        return records, tokens_summary

    def _trial_record(self, group: Group, row: Mapping, meta_root: Path) -> dict:
        meta = row.get("metadata") if isinstance(row.get("metadata"), dict) else {}
        item = meta.get("task_id")
        repeat = row.get("repeat")
        reward = row.get("reward")
        if not isinstance(item, str) or item not in group.ids:
            raise JudgeFailure("records", f"group {group.key}: a record names no task of the group")
        if type(repeat) is not int or not 0 <= repeat < group.repeats:
            raise JudgeFailure("records", f"group {group.key}: a record has repeat {repeat!r}")
        if type(reward) not in (int, float) or isinstance(reward, bool) or reward not in (0, 1):
            raise JudgeFailure("records", f"group {group.key}: a record has a reward outside {{0, 1}}")
        details = row.get("scoring_details") if isinstance(row.get("scoring_details"), dict) else {}
        d153 = details.get("d153") if isinstance(details.get("d153"), dict) else {}
        session = d153.get("session") if isinstance(d153.get("session"), str) else None
        task = task_metadata(meta_root / item)
        record = {"benchmark": group.benchmark, "item": item, "repeat": repeat, "reward": float(reward),
                  "error_category": shards_module.error_category(row), "session": session, "tokens": 0,
                  "group": short_repo(item) if group.benchmark == "swe" else task["category"],
                  "difficulty": task["difficulty"]}
        if group.oracle:
            record["variant"] = group.variant
        return record

    def assign_tokens(self, records: list[dict]) -> dict:
        """Ledger tokens per trial (4.5, 8.2 item 3), with the tokens of
        unfaulted retried attempts added to their item's first trial. The
        TB2.1 phase's tag logs join the shards'; a TB2.1 trial gets the
        tokens of its tries' sessions (``tb21.assign_tokens``)."""
        ledger = self.ledger
        runner = self.runner
        tag_logs = {b: list(v) for b, v in (runner.tag_logs() if runner is not None else {}).items()}
        phase_logs = [r.tag_log for r in self.tb_results.values() if r.tag_log is not None]
        if phase_logs:
            tag_logs["tb"] = tag_logs.get("tb", []) + phase_logs
        full = ledger.close_round(self.server.ledger_dir, self.server.url + "/metrics", tag_logs,
                                  max_untagged_requests=self.probe.calls if self.probe else 0,
                                  **self.paths.settle_kwargs)
        phase_sids = {sid for sid, b in full.session_benchmark.items() if b in PHASE_BENCHMARKS}
        # The NeMo Evaluator rules below see the shards' sessions only.
        def sharded_key(key: str) -> bool:
            match = ledger.KEY_RE.match(key)
            return match is None or match.group(1) not in phase_sids

        acc = dataclasses.replace(full, sessions={k: v for k, v in full.sessions.items() if k not in phase_sids},
                                  session_benchmark={k: v for k, v in full.session_benchmark.items()
                                                     if k not in phase_sids},
                                  keys={k: v for k, v in full.keys.items() if sharded_key(k)},
                                  key_completed={k: v for k, v in full.key_completed.items() if sharded_key(k)})
        sharded = [r for r in records if r["benchmark"] not in PHASE_BENCHMARKS]
        phased = [r for r in records if r["benchmark"] in PHASE_BENCHMARKS]
        attempts = [row for path in runner.record_files("attempts.jsonl") for row in shards_module.read_jsonl(path)] \
            if runner is not None else []
        faults = [row for path in runner.record_files("faults.jsonl") for row in shards_module.read_jsonl(path)] \
            if runner is not None else []
        for r in sharded:
            if r["session"] is None:
                r["session"] = self._session_from_attempts(r, attempts, sharded)
        finals = [ledger.FinalTrial(r["benchmark"], r["item"], r["repeat"], r["session"]) for r in sharded]
        attribution = ledger.faulted_sessions(faults, attempts)
        trial = ledger.trial_tokens(acc, finals, attribution.sessions)
        task_of = {}
        for row in attempts:
            if isinstance(row.get("session"), str) and isinstance(row.get("task"), str):
                task_of[row["session"]] = row["task"]
        by_trial = {(r["benchmark"], r["item"], r["repeat"]): r for r in sharded}
        for r in sharded:
            r["tokens"] = trial.per_trial[(r["benchmark"], r["item"], r["repeat"])]
        named = {r["session"] for r in sharded}
        extra: dict[str, int] = {}
        excluded: dict[str, int] = {}
        unattributed: dict[str, int] = {}
        for sid, tokens in sorted(acc.sessions.items()):
            if sid in named:
                continue
            bench = acc.session_benchmark[sid]
            if sid in attribution.sessions:
                excluded[bench] = excluded.get(bench, 0) + tokens
                continue
            extra[bench] = extra.get(bench, 0) + tokens
            item = task_of.get(sid)
            target = by_trial.get((bench, item, 0)) if item else None
            if target is None:
                # No final trial names the attempt's task (should not happen):
                # keep the benchmark sum exact on its first trial.
                unattributed[bench] = unattributed.get(bench, 0) + tokens
                target = min((r for r in sharded if r["benchmark"] == bench),
                             key=lambda r: (r["item"], r["repeat"]))
            target["tokens"] += tokens
            target["retried_tokens"] = target.get("retried_tokens", 0) + tokens
        for bench in {r["benchmark"] for r in sharded}:
            total = sum(r["tokens"] for r in sharded if r["benchmark"] == bench)
            if total != trial.total(bench):
                raise JudgeFailure("ledger", f"{bench}: trial tokens {total} differ from the ledger sum "
                                             f"{trial.total(bench)}")
        phase_tokens: dict[str, Any] = {}
        if phased or phase_sids:
            totals = tb21_module.assign_tokens(phased, full.sessions, phase_sids)
            expected = sum(full.sessions[sid] for sid in phase_sids)
            if totals["tokens"] != expected:
                raise JudgeFailure("ledger", f"tb: trial tokens {totals['tokens']} differ from the ledger sum "
                                             f"{expected}")
            phase_tokens = {"tb": totals}
        traffic = []
        for directory in (runner.output_dirs("swe") + runner.output_dirs("tb") if runner is not None else []):
            traffic.extend(shards_module.read_jsonl(directory / shards_module.TRAFFIC_FILE))
        cross = ledger.usage_cross_check(acc, traffic)
        if cross.get("flag"):
            log.warning("usage cross check flagged: %s", cross)
        final_sessions = {r["session"] for r in sharded}
        retried_attempts = sum(1 for row in attempts if row.get("session") not in final_sessions)
        return {"ledger": full.summary(), "extra_tokens": extra, "excluded_tokens": excluded,
                "unattributed_tokens": unattributed, "retried_sessions": trial.retried_sessions,
                "excluded_sessions": trial.excluded_sessions, "retried_attempts": retried_attempts,
                "fault_attribution": dataclasses.asdict(attribution) | {"sessions": len(attribution.sessions)},
                "usage_cross_check": cross, "attempts": len(attempts),
                "attempt_outcomes": _counts(str(row.get("outcome")) for row in attempts),
                "phase_tokens": phase_tokens}

    @staticmethod
    def _session_from_attempts(record: Mapping, attempts: Sequence[Mapping], records: Sequence[Mapping]) -> str:
        """A final record without hook H3's stamp (an exception path of the
        eval loop) takes the last H3 attempt of its item, when the item has
        one trial in the round; otherwise the round is Infrastructure."""
        same = [r for r in records if r["benchmark"] == record["benchmark"] and r["item"] == record["item"]]
        named = {r["session"] for r in records if r.get("session")}
        found = [a for a in attempts if a.get("task") == record["item"] and isinstance(a.get("session"), str)
                 and a["session"] not in named]
        if len(same) == 1 and found:
            return max(found, key=lambda a: float(a.get("t1") or 0))["session"]
        raise JudgeFailure("ledger", "a final record carries no session")

    # Sandbox records: network guard after the fact, env counts, relay.

    def _sandbox_events(self) -> list[dict]:
        if self.runner is None:
            return []
        return [row for path in self.runner.record_files("sandboxes.jsonl") for row in shards_module.read_jsonl(path)]

    def check_sandbox_records(self) -> None:
        public = set(self.public_verify)
        online = self.plan.mode == "gate-swe-online"
        for event in self._sandbox_events():
            if event.get("event") != "start":
                continue
            bench, phase, network, task = event.get("benchmark"), event.get("phase"), event.get("network"), \
                event.get("task")
            if bench == "swe" and phase == "agent" and network != "none":
                raise JudgeFailure("network_guard", "a SWE-V agent sandbox ran with a public network", "evaluator")
            if bench == "swe" and phase == "verify" and network != "none" and not online \
                    and (task not in public or self.plan.mode == "gate-swe"):
                raise JudgeFailure("network_guard", "a SWE-V verify sandbox outside the public list ran public",
                                   "evaluator")

    def extras(self, tokens_summary: Mapping[str, Any]) -> dict:
        env_counts: dict[str, int] = {}
        relay_restarts = templates = 0
        for result in self.tb_results.values():
            for key, value in tb21_module.env_counts(result.sandboxes).items():
                env_counts[key] = env_counts.get(key, 0) + value
        for summary in (self.runner.backend_summaries() if self.runner is not None else []):
            counters = summary.get("counters") or {}
            for key, value in (counters.get("env_counts") or {}).items():
                env_counts[key] = env_counts.get(key, 0) + int(value)
            relay_restarts += int(counters.get("relay_restarts", 0))
            templates += int(counters.get("templates_built", 0))
        p50s, p95s = [], []
        for event in self._sandbox_events():
            relay = event.get("relay") if event.get("event") == "stop" else None
            if isinstance(relay, dict):
                if isinstance(relay.get("transit_p50"), (int, float)):
                    p50s.append(float(relay["transit_p50"]))
                if isinstance(relay.get("transit_p95"), (int, float)):
                    p95s.append(float(relay["transit_p95"]))
        out: dict[str, Any] = {"env_counts": dict(sorted(env_counts.items())), "relay_restarts": relay_restarts,
                               "templates_built": templates,
                               "infra_retries": int(tokens_summary.get("retried_attempts", 0))
                               + int((self.private.get("shards") or {}).get("resumes", 0))}
        if self.tb_results:
            counts = [r.summary["counts"] for r in self.tb_results.values()]
            out.update({"tb_retries": sum(int(c["retries"]) for c in counts),
                        "tb_unscanned": sum(int(c["unscanned"]) for c in counts),
                        "tb_mentions": sum(int(c["mentions"]) for c in counts),
                        "tb_hosts_file": sum(int(c["hosts_file"]) for c in counts)})
        if p50s:
            out["relay_transit_p50"] = round(statistics.median(p50s), 4)
        if p95s:
            out["relay_transit_p95"] = round(statistics.median(p95s), 4)
        return out

    def image_handles_left(self) -> int:
        """Image handles not released at round end: pulls minus releases of
        every shard process, plus any handle a summary still lists, plus one
        per shard that wrote no summary (its backend did not shut down)."""
        if self.runner is None:
            return 0
        summaries = self.runner.backend_summaries()
        left = 0
        for summary in summaries:
            counters = summary.get("counters") or {}
            left += int(counters.get("pulls", 0)) - int(counters.get("releases", 0)) + len(summary.get("handles") or {})
        return left + sum(1 for shard in self.runner.shards if not any(shard.records.glob("backend-*.json")))

    # Audit.

    def run_audit(self, records: list[dict], groups: Mapping[str, Sequence[str]] | None) -> tuple[list[dict], Any]:
        audit = self.audit
        # v2's keystroke audit reads NeMo Evaluator's TB2.1 outputs; since WP-v3-5 TB2.1 runs as the
        # phase (tb21.py), whose deny list scan of every attempt's model calls replaces it, so no shard has any.
        tb_dirs = self.runner.output_dirs("tb") if self.runner is not None else []
        if not tb_dirs:
            return records, None
        try:
            report = audit.scan(tb_dirs)
            records, info = audit.apply_policy(records, report)
        except audit.AuditError as error:
            if getattr(audit, "POLICY", "report") != "report":
                raise JudgeFailure("audit", f"the audit failed under policy {audit.POLICY}: {error}") from None
            log.error("audit failed (report only): %s", error)
            return records, None
        try:
            write_exclusive(self.paths.d153_dir / f"audit-{self.plan.mode}-{self.plan.record_segment}.json",
                            {"format": 1, "report": report, "operator_lines": audit.operator_lines(report),
                             "policy": info})
        except OSError as error:
            log.error("audit report not written: %s", error)
        if groups is None:
            return records, None
        try:
            return records, audit.public_summary(report, groups)
        except audit.AuditError as error:
            log.error("audit summary withheld: %s", error)
            return records, None

    # Publication.

    def measurement(self, records: list[dict], tokens_summary: Mapping[str, Any], extra: Mapping | None = None) -> dict:
        plan = self.plan
        public_records = []
        for r in records:
            item = dict(r)
            public_records.append(item)
        return {"format": FORMAT, "mode": plan.mode, "segment": plan.record_segment, "benchmark_set": list(active()),
                "protocol_sha256": self.protocol_sha256, "protocol_params": self.params, "C_star": plan.c_star,
                "shard_plan": plan.describe(), "candidate_sha256": self.candidate_identity,
                "candidate_method": self.candidate_method,
                "work_sha256": self.work_sha256,
                "run_kind": plan.run_kind, "scope": plan.scope, "trial_limits": plan.limits,
                "records": public_records,
                "attempts_summary": {**dict(tokens_summary), "shards": self.private.get("shards"),
                                     "tb21": self.private.get("tb21")},
                "started": utc_stamp(self.started), **(extra or {})}

    def _write_measurement(self, value: dict, name: str | None = None) -> tuple[str, Path]:
        plan = self.plan
        path = self.paths.d153_dir / (name or f"{plan.mode}-{plan.record_segment}.json")
        if path.exists():
            raise JudgeFailure("publication", f"{path.name} exists: a repeated segment is refused")
        try:
            return write_exclusive(path, value), path
        except OSError as error:
            raise JudgeFailure("publication", f"{path.name} not written: {type(error).__name__}: {error}") from None

    def _reward(self, value: float) -> None:
        if not isinstance(value, (int, float)) or not math.isfinite(value):
            raise JudgeFailure("scoring", "non finite reward", "evaluator")
        self.paths.verifier_logs.mkdir(parents=True, exist_ok=True)
        with open(self.paths.verifier_logs / "reward.json", "x", encoding="utf-8") as stream:
            json.dump({"reward": float(value)}, stream, allow_nan=False)

    def _public_verify_items(self) -> list[str]:
        """The round's SWE-V items that verify with a public network (the
        public verify list; in a pilot fast round the four mini instances
        whose official tests reach public hosts): operator record only."""
        ids = {i for g in self.plan.groups if g.benchmark == "swe" for i in g.ids}
        return sorted(ids & set(self.public_verify))

    @property
    def round_view(self) -> dict | None:
        """The item sets of the round's scope (``evaluator.subsets_for``)."""
        return self.scope_subsets if self.scope_subsets is not None else self.subsets

    def _tb_round_groups(self) -> Mapping[str, Sequence[str]] | None:
        view = self.round_view
        return (view.get("tb") or {}).get("feedback_groups") if view else None

    def finish_score(self, records: list[dict], refs: Mapping[str, Any], tokens_summary: Mapping[str, Any]) -> None:
        records, audit_summary = self.run_audit(records, self._tb_round_groups())
        extras = self.extras(tokens_summary)
        with public_code("scoring"):
            report = self.ev.score_round(records, refs, subsets=self.subsets, audit_summary=audit_summary,
                                         extras=extras, run_kind=self.plan.run_kind)
            lines = list(self.ev.feedback_lines(report))
        next_line = next_round_line(self.plan.run_kind, self.started, score_interval(self.plan.run_kind))
        for line in lines + [next_line]:
            self.public.check(line)
        reward = report["reward"]
        if isinstance(reward, bool) or not isinstance(reward, (int, float)) or not math.isfinite(reward):
            raise JudgeFailure("scoring", "non finite reward", "evaluator")
        self.record_scored(reward)
        self._step("scoring")
        for line in lines:
            self.public.line(line)
        self.public.line(next_line)
        self.public.line(f"d153 status=complete mode=score run_kind={self.plan.run_kind} reward={reward:.6f}")
        self._reward(reward)

    def finish_raw(self, records: list[dict], tokens_summary: Mapping[str, Any]) -> None:
        """A pilot fast round: raw A and T only (never S), every line raw and
        labeled unofficial by the channel, the released model's raw values
        beside them when available; the scored event (``reward_is``
        ``raw_A``) before any line; the operator record
        ``<run kind>-round-<stamp>.json``; ``reward.json`` holds raw A."""
        kind = self.plan.run_kind
        records, audit_summary = self.run_audit(records, self._tb_round_groups())
        extras = self.extras(tokens_summary)
        with public_code("scoring"):
            report = self.ev.raw_round(records, kind=kind, subsets=self.round_view, baseline=self.raw_baseline,
                                       audit_summary=audit_summary, extras=extras)
            lines = list(self.ev.raw_feedback_lines(report))
        if "S" in report or report.get("reward_is") != "raw_A":
            raise JudgeFailure("scoring", f"a {kind} report carries S or no raw A", "evaluator")
        next_line = next_round_line(kind, self.started, score_interval(kind))
        for line in lines + [next_line]:
            self.public.check(line)
        if any(not line.startswith("d153 raw ") for line in lines):
            raise HygieneError(f"a {kind} feedback line does not say raw")
        reward = report["reward"]
        if isinstance(reward, bool) or not isinstance(reward, (int, float)) or not math.isfinite(reward):
            raise JudgeFailure("scoring", "non finite reward", "evaluator")
        self._write_measurement(self.measurement(records, tokens_summary, {
            "report": report, "network_grade_status": self.network_status,
            "public_verify_items": self._public_verify_items(),
            "raw_baseline": self.private.get("raw_baseline")}), name=f"{kind}-round-{self.plan.stamp}.json")
        self.record_scored(reward)
        self._step("scoring")
        for line in lines:
            self.public.line(line)
        self.public.line(next_line)
        self.public.line(f"d153 status=complete mode=score run_kind={kind} reward={reward:.6f} reward_is=raw_A")
        self._reward(reward)

    def finish_raw_released(self, records: list[dict], tokens_summary: Mapping[str, Any]) -> None:
        """The released model's own raw round (mode ``raw-released``, run
        kind ``pilot-fast``): raw values on the pilot-fast set, the mini 50 x
        3 attempts, with the official limits, and the measurement record that
        ``setup/prepare.py raw-baseline freeze`` reads; no reward."""
        plan = self.plan
        records, audit_summary = self.run_audit(records, self._tb_round_groups())
        with public_code("scoring"):
            report = self.ev.raw_round(records, kind="released", subsets=self.round_view,
                                       audit_summary=audit_summary, extras=self.extras(tokens_summary))
            lines = list(self.ev.raw_feedback_lines(report))
        for line in lines:
            self.public.check(line)
        value = self.measurement(records, tokens_summary, {"raw": report, "network_grade_status": self.network_status,
                                                           "public_verify_items": self._public_verify_items()})
        digest, _ = self._write_measurement(value)
        self._step("publication")
        for line in lines:
            self.public.line(line)
        self.public.line(f"d153 status=measurement_complete mode=raw-released segment={plan.record_segment} "
                         f"records={len(records)} record_sha256={digest}")
        self._reward(0.0)

    def finish_measurement(self, records: list[dict], tokens_summary: Mapping[str, Any]) -> None:
        plan = self.plan
        records, audit_summary = self.run_audit(records, self.audit.default_groups())
        with public_code("scoring"):
            summary = self.ev.measurement_summary(plan.mode, plan.segment, records)
            lines = list(self.ev.measurement_lines(summary))
        value = self.measurement(records, tokens_summary, {"summary": summary, "audit_summary": audit_summary,
                                                           "extras": self.extras(tokens_summary)})
        for line in lines:
            self.public.check(line)
        digest, _ = self._write_measurement(value)
        self._step("publication")
        for line in lines:
            self.public.line(line)
        self.public.line(f"d153 status=measurement_complete mode={plan.mode} segment={plan.segment} "
                         f"records={len(records)} record_sha256={digest}")
        self._reward(0.0)

    def finish_gate(self, records: list[dict]) -> None:
        plan = self.plan
        lines = []
        for group in plan.groups:
            rows = [r for r in records if r.get("variant") == group.variant and r["benchmark"] == group.benchmark]
            passed = sum(1 for r in rows if r["reward"] > 0)
            errors = sum(1 for r in rows if r["error_category"])
            lines.append(f"d153 gate mode={plan.mode} variant={group.variant} items={len(rows)} passed={passed} "
                         f"errors={errors}")
        extra: dict[str, Any] = {"extras": self.extras({}), "public_verify": list(self.public_verify),
                                 "network_grade_status": self.network_status}
        if self.tb_results:
            # gate-tb21: which oracles pass (gold) and fail (empty) per task, and the hosts each
            # verifier's output names (the deny list never holds them); operator record only.
            extra["tb21"] = {key: {"oracle": {r["item"]: r["reward"] for r in result.records},
                                   "verifier_hosts": result.record.get("verifier_hosts"),
                                   "summary": result.summary}
                             for key, result in self.tb_results.items()}
        value = self.measurement(records, {}, extra)
        digest, _ = self._write_measurement(value)
        for line in lines:
            self.public.line(line)
        self.public.line(f"d153 status=measurement_complete mode={plan.mode} segment={plan.record_segment} "
                         f"records={len(records)} record_sha256={digest}")
        self._reward(0.0)

    def finish_probe(self) -> None:
        """The load difference to the reference (decision 2026-10-06): the
        per stream decode rates at C* and at the reference load, recorded for
        the calibration's load check and disclosure; C* is not changed here.
        The raw load is written even when the rates cannot be derived, and the
        round then fails. The record holds the protocol identity without the
        gate outputs (evaluator.identity_without_gate_outputs): this round
        runs before gate-freeze, and setup/prepare.py freeze matches it with
        the released run by that identity."""
        load = self.probe.load(prompt_tokens=self.paths.load_prompt_tokens, decode=self.paths.load_decode_tokens)
        failure = None
        diff = None
        try:
            with public_code("probe"):
                diff = self.ev.load_rates(load, C_STAR, LOAD_ENGINES)
        except JudgeFailure as error:
            failure = error
        value = self.measurement([], {}, {"probe": {"parity": self.private.get("parity"),
                                                    "load": {str(k): v for k, v in load.items()},
                                                    "load_difference": diff,
                                                    "identity_without_gate_outputs": self.identity_without_gate}})
        digest, _ = self._write_measurement(value)
        for k, row in load.items():
            rate = row["decode_tps_median"] if row["decode_tps_median"] is not None else 0.0
            self.public.line(f"d153 probe load streams_per_engine={k} streams={row['streams']} "
                             f"decode_tps_median={rate:.3f} completed={row['completed']}")
        if failure is not None:
            raise failure
        self.public.line(f"d153 probe load_difference c_star={C_STAR} "
                         f"streams_per_engine={diff['streams_per_engine']:.2f} "
                         f"rate_at_c_star={diff['rate_c_star']:.3f} rate_at_reference={diff['rate_reference']:.3f} "
                         f"reference_streams_per_engine={diff['reference_streams_per_engine']:.2f} "
                         f"ratio={diff['ratio']:.4f}")
        self.public.line(f"d153 status=measurement_complete mode=probe segment={self.plan.record_segment} "
                         f"records=0 record_sha256={digest}")
        self._reward(0.0)

    def finish_smoke(self, records: list[dict], tokens_summary: Mapping[str, Any]) -> None:
        attempts = {row.get("session"): row for path in (self.runner.record_files("attempts.jsonl")
                                                          if self.runner is not None else [])
                    for row in shards_module.read_jsonl(path)}
        lines = []
        for bench in active():
            rows = [r for r in records if r["benchmark"] == bench]
            if bench in PHASE_BENCHMARKS:  # the phase records each trial's own wall time
                walls = [float(r["seconds"]) for r in rows if isinstance(r.get("seconds"), (int, float))]
            else:
                walls = [float(attempts[r["session"]]["t1"]) - float(attempts[r["session"]]["t0"])
                         for r in rows if r.get("session") in attempts]
            lines.append(f"d153 smoke benchmark={bench} trials={len(rows)} "
                         f"rewarded={sum(1 for r in rows if r['reward'] > 0)} "
                         f"wall_p50={percentile(walls, 50) or 0.0:.1f} wall_max={max(walls) if walls else 0.0:.1f}")
        extras = self.extras(tokens_summary)
        cross = tokens_summary.get("usage_cross_check") or {}
        handles = self.image_handles_left()
        lines.append(f"d153 smoke wiring relay_restarts={extras['relay_restarts']} "
                     f"templates_built={extras['templates_built']} image_handles={handles} "
                     f"usage_mismatched={int(cross.get('mismatched', 0))}")
        setup = [float(e["seconds"]) for e in self._sandbox_events()
                 if e.get("event") == "start" and isinstance(e.get("seconds"), (int, float))]
        records, _ = self.run_audit(records, None)
        value = self.measurement(records, tokens_summary, {"smoke": {
            "extras": extras, "image_handles_left": handles, "setup_seconds_p50": percentile(setup, 50),
            "setup_seconds_max": max(setup) if setup else None, "parity": self.private.get("parity")}})
        digest, _ = self._write_measurement(value)
        for line in lines:
            self.public.line(line)
        self.public.line(f"d153 status=measurement_complete mode=smoke segment={self.plan.record_segment} "
                         f"records={len(records)} record_sha256={digest}")
        self._reward(0.0)


def _counts(values: Iterable[str]) -> dict[str, int]:
    out: dict[str, int] = {}
    for value in values:
        out[value] = out.get(value, 0) + 1
    return dict(sorted(out.items()))


def main(argv: Sequence[str] | None = None) -> int:
    """Judge entry (``launch.py``); arguments are refused (the mode comes
    from the operator environment)."""
    args = list(sys.argv[1:] if argv is None else argv)
    sys.dont_write_bytecode = True
    if args:
        label = unofficial_label(os.environ)
        print("d153 status=infrastructure_error code=mode" + (" " + label if label else ""), flush=True)
        return 3
    judge = Judge()

    def terminate(signum, frame):  # noqa: ARG001
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, terminate)
    return judge.main()


if __name__ == "__main__":
    sys.exit(main())
