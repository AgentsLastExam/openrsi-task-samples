"""Score, feedback, calibration format 4, protocol identity and assessment of
the d153 Judge (DESIGN_v3 sections 8 and 3.3, review R3 and R23; WP8; V3_PLAN.md
"Score" and WP-v3-5).

Version 3 (V3_PLAN.md, WP-v3-5): the benchmark set is SWE-bench Verified and
Terminal-Bench 2.1 (``shards.ACTIVE_BENCHMARKS``). ``A_swe`` is NeMo
Evaluator's pass@1 as before; ``A_tb`` is 100 times the mean verifier reward
over all 89 x 5 Terminal-Bench 2.1 attempts (avg@5), in which an attempt left
without a reward after its retries (category ``infrastructure``, or
``agent_error`` when Pi itself failed with every model call answered) or
whose model calls show a request on the deny list (category ``denied``) counts 0
(the Judge's ``tests/tb21.py`` writes those records); ``A = (A_swe + A_tb) /
2``, equal weights, and ``S = A``. Standard errors: ``se_swe`` across items
as before, ``se_tb`` = 100 x the sample standard deviation of the 89 per task
mean rewards over sqrt(89), and ``se_A = sqrt(se_swe^2 + se_tb^2) / 2``. A
Terminal-Bench 2.1 reward may be fractional in [0, 1]; its A, groups, alignment
and bootstrap use mean rewards, never NeMo Evaluator's binary pass@1. The
calibration is format 4 (A0 and T0 per benchmark of this set, and A0 their
equal weight mean); a format 3 calibration of v2 is refused. Every
Terminal-Bench 2.1 task is in every round (no split is disjoint from its
scored tasks), so its round set and its pilot-fast set are both all 89, 5
attempts each. The decisions below are v2's where v3 does not change them.

Decisions in force (task owner, 2026-10-05 and 2026-10-06; they supersede
DESIGN_v3 8.3 to 8.5 where the two differ):

1. Score. ``S = A``, the resolve rate alone (decision 35 of 2026-10-09,
   which suspends decision 1's token term ``2 * min(4, max(-1, tau))`` for
   this version). T, T0 and tau stay measured and printed, labeled as
   reported only: they are never added or subtracted and never offset an
   accuracy drop. Every output lists A first, T separately, and S after
   them.
2. Rounds. A scored round evaluates a FIXED stratified held out subset,
   frozen before calibration in ``tests/assets/round-subsets.json`` (SWE-V
   150 of the 450 held out instances stratified by repository), each item
   once, feedback in groups of at least 10 items. Calibration provides T0
   and A0 for the round subset (round feedback) and for the full held out
   set (FINAL).
5. Pilot. Pilot runs with light rounds and no FINAL come before the
   official run, as a run kind, not a separate code path. Decision 28 a
   (2026-10-06) retired the run kinds ``pilot`` (scored with S against a
   calibration on the round subset) and ``pilot-raw`` (raw values on the
   round subset): every pilot rung runs ``pilot-fast`` (below), so only the
   ``official`` run kind is calibrated, and before the official run nothing
   but the calibration and alignment runs evaluates a held out item
   (decision 30 of 2026-10-09 withdrew the P2 plan's pilot rounds on held
   out items, below).
22. SWE only (2026-10-06), replaced by V3_PLAN.md WP-v3-5: the protocol's
   benchmark set is ``shards.ACTIVE_BENCHMARKS``, the one constant every
   function here reads at call time (``active()``), SWE-bench Verified and
   Terminal-Bench 2.1 since v3. Rounds evaluate the SWE-V 150 subset once
   and all 89 TB2.1 tasks 5 times; the FINAL is 450 x 5 and 89 x 5; the
   released run is 500 x 5 (alignment against the card's 51.56) and 89 x 5
   (against the card's 24.58), the control 450 x 3 and 89 x 5; A is the
   equal weight mean of the two; tau (reported only) the equal weight mean
   of their log2 ratios; the protocol identity names the set.

Pilot fast rounds (run kind ``pilot-fast``, task owner decisions 25, 26
and 28 a of 2026-10-06 and decision 30 of 2026-10-09). The one pilot run
kind, unofficial; it may start before the gate freeze and the calibration.
Its score rounds evaluate the FIXED swe-bench-verified-mini 50, the
``mini`` split of ``splits.json`` that Work also uses as its dev proxy
(``FAST_SETS``; the ``pilot_fast`` section of ``round-subsets.json``,
``subsets_for(..., "fast")``), not a part of the held out 450, so pilots
never touch the held out set. Every item runs ``FAST_REPEATS`` (3) times,
each attempt under the official per trial limits (the recipe's own: 200
iterations, 10800 s per instance, 1800 s per command, temperature 1.0;
nothing lowered), so a round holds 150 trials (avg@3,
as arXiv 2609.39982 and 2606.12344 evaluate this same mini set; the recipe
itself runs 5 repeats on the full 500). Decision 30 replaced the P2 plan's
pilot rounds on 100 held out items of the round subset (decision 29 b)
before any of them ran; P1's form (one attempt with quick limits of 50
iterations and 1800 s) measured another objective. The four mini
instances whose official tests reach public hosts get the Judge's public
verify like any instance of the public verify list. The rounds report raw
values only: A, the mean over the attempts of the per attempt accuracy
(equal to NeMo Evaluator's pass@1 over the 150 trials, the mean over items
of the solved share of their attempts), its standard error across items
(``a_standard_error``), the per attempt accuracies (``attempt_accuracies``,
one line) and the mean counted output tokens per trial T over all 150
trials (no T0, no tau and never S; every line says ``raw``;
``reward.json`` holds raw A, ``reward_is=raw_A``). The released model's
raw values beside them come from its own ``raw-released`` round of the
same kind, set, limits and attempts (``tests/assets/raw-baseline-fast.json``,
``setup/prepare.py raw-baseline --kind pilot-fast``) while that file holds
them for the same set and protocol identity. Every public line of such a
round is labeled unofficial by the Judge; its values are not comparable to
official rounds, and since Work sees the same 50 through its dev proxy
they show whether the agent climbs, not held out generalization.

Accuracy (DESIGN_v3 8.1, 8.3; V3_PLAN.md "Score"). ``a_swe`` is NeMo
Evaluator's pass@1 of SWE-V, computed by its own functions on the trial
records (mean over problems of c_i / n_i, c_i the trials with reward > 0,
rounded to 4 decimals); ``a_tb`` is the mean over tasks of each task's mean
reward (avg@k; with k attempts of every task, the mean over all attempts).
With one benchmark in the set, ``A = 100 * a_b`` and ``tau = log2(T0_b /
max(T_b, 1))``. With both, ``A = (A_swe + A_tb) / 2`` and ``tau`` the mean of
the two log2 ratios (equal weights, V3_PLAN.md). ``T_b`` is the mean counted
tokens per trial of benchmark b.

``nel_headline`` calls ``nemo_evaluator.metrics.headline.headline_score_metrics``
(the headline numbers and the reference's intervals). ``nel_pass1`` calls
``nemo_evaluator.metrics.pass_at_k.aggregate_pass_at_k`` with the problem list
``headline_score_metrics`` builds (``metrics/headline.py:88-96``), which gives
the same pass@1 value without the bootstrap and without scipy; the Judge uses
it for group values and to recompute calibration references, and the tests
assert that both agree. A fractional SWE-V reward (NeMo Evaluator would switch
to ``mean_reward``), a TB2.1 reward outside [0, 1] or a record still tagged
``infra_error`` is Infrastructure.

Interfaces
----------
Trial records (I8, written by the Judge driver): mappings or dataclasses with
``benchmark`` (``swe`` or ``tb``; a few aliases are accepted; a benchmark
outside the protocol's set is Infrastructure where records are indexed), ``item``,
``repeat``, ``reward`` (0 or 1), ``tokens`` (non negative int),
``error_category`` (NeMo Evaluator's category or None). Gate records also
carry ``variant`` (``gold`` or ``empty``), or the measurement's segment names
the variant.

Measurement (I11): ``{format: 3, mode, segment, protocol_sha256, C_star,
shard_plan, candidate_sha256, records, attempts_summary}``, optionally
``protocol_params`` (then ``setup/prepare.py freeze`` cross checks the
identity against the repository).

Judge side calls: ``load_round_subsets()``, ``protocol_identity(params=...)``,
``check_calibration(...)`` (returns the references), ``score_round(...)`` and
``feedback_lines(...)`` for score mode (every round's accuracy line also
gives the standard error of A, ``se``: ``a_standard_error``), ``subsets_for(...)`` (the item sets
of a round's scope), ``raw_baseline_status(...)``, ``raw_round(...)`` and
``raw_feedback_lines(...)`` for pilot fast rounds and the ``raw-released``
round, ``measurement_summary(...)`` and
``measurement_lines(...)`` for measurement modes (released segment A carries
the interim futility verdict). ``LINE_PATTERNS`` lists every line shape this
module prints, for the stdout hygiene check. Infrastructure messages never
name a held out item.

Protocol identity (I13, DESIGN_v3 8.5 with the review additions; scoped to
the evaluation on 2026-10-06): sha256 of a canonical JSON of the components
that decide how a candidate is measured and which candidates the Judge
admits, and of nothing that only Work uses. The evaluation stays fixed while
the Work side is tuned between pilot rungs, so a change of the instruction,
of Work's tools (``dev.py``, ``egress.py`` and the rest of
``environment/tools`` outside the Judge's copies), of Work's venvs or of the
docs keeps the identity and the calibration. The components: every
``tests/*.py`` and ``tests/*.sh`` file, every file below ``tests/d153nel/``
(recipe copies and nel-pins.json included) and below ``tests/assets/harbor/``
(task tars, registry, overrides, overlays, pins), the assets ``splits.json``,
``images.json``, ``network-grade.json``, ``network-grade-allowed.json``,
``round-subsets.json``, ``harness-pin.json``, ``model-files.json`` and the
model gate references ``reference-*.json``, the environment files
``runtime/layers.json``, ``locks/verify-mirror.lock``,
``locks/judge-serve.txt`` and ``locks/nel-judge.txt``, the protocol's
benchmark set (``benchmarks``, decision 22), the Judge views of
three files that Work shares (``JUDGE_VIEWS``: of ``sources.json`` the serve
base and L_agent stage images, NeMo Evaluator, Harbor, the layers, the
mirror, the two Judge locks, the released model and the Megatron-Bridge and
Megatron-LM commits whose frozen lock builds the train venv (it merged LoRA
candidates until full SFT became the only method, P2 plan of 2026-10-08; the
pins stay in the view); of ``data-policy.json`` the keys the Judge's data gate reads; of
``prepared-authority.json`` the image trees of the NeMo Evaluator and serve
venvs, the layers, the verify mirror and the protocol environment root, the
released weights and the CUDA foundation lock of that train venv), and,
explicitly, the allowed public verify set, the frozen public verify list,
the Harbor wheel sha256 of ``nel-judge.txt``, the SWE-V and TB2.1 digest
lists of ``images.json`` and the run parameters (C*, trial shaping, optional
shard plans). Python bytecode is never part of it. The environment files
are read below an environment root: the argument, else
``$D153_PROTOCOL_ENV_ROOT``, else the repository's ``environment/`` beside
``tests/``, else ``/opt/d153/environment`` (the image path the SIF build
must provide).

Identity without the gate outputs: the gate run itself decides two protocol
files before the calibration (``GATE_OUTPUTS``): ``setup/prepare.py
gate-freeze`` writes ``network-grade.json`` from its records, and ``subsets
--replace`` may rewrite ``round-subsets.json`` after a TB2.1 gate (only when
the set names TB2.1). The
probe round runs in that gate run, so its protocol identity differs from the
released run's by these two files. ``identity_without_gate_outputs`` is the
same sha256 without them (and without the public verify list they carry);
the probe records it, and ``setup/prepare.py freeze`` requires it to equal
the repository's with the released run's parameters.

Work side digest (provenance only, never a gate): ``work_identity`` hashes
what the identity leaves out on purpose: the Work view of the prepared
authority (Work's tool tree ``/opt/task-tools``, the Work locks, the whole
``/opt/d153`` tree with the dev verify's web replays, the Work venvs, Work's
dev rows, the baked pool's source index and report), the whole bytes of the
three shared files, the protected n-gram table (its scheme and key handling
are Judge code; it is rebuilt when the instruction changes) and
``workspace-source.json``. Every measurement and the calibration's inputs
record it, so a rung shows which Work side it ran with.

Load check (task owner decision 2026-10-06; it replaces the DESIGN_v3 2.8
rule that kept C* only while the per stream decode rate at 19 streams per
engine stayed at 0.8 of the rate at 8, which the measurement of 2026-10-05
showed no C* meets on H200). C* stays 75, about 19 trials per engine against
about 7.5 in the reference run; the probe measures the per stream decode rates at both
loads and the calibration discloses them (``load_rates``). ``load_check``
tests the released run instead: per benchmark, the share of trials that
NeMo Evaluator ended on a time cap (``TIMEOUT_CATEGORIES``) must not be
above the reference expectation by more than its binomial noise (z 2.24).
The reference expectation keeps the observed timeouts minus those the load
explains: the load adds ``tokens * (1 / r_C - 1 / r_ref)`` seconds of decode
to a trial (``r_C`` and ``r_ref`` the probe's rates at C* / 4 and at 7.5
streams per engine; prefill is left out, that measurement saw equal first
token latencies in multi turn loops at both loads). A solve timeout counts
as caused by the load with probability added seconds over the benchmark's
smallest agent cap (``AGENT_CAP_SEC``, the remaining work taken as uniform
over the cap; INFERRED model), a model call timeout as caused by the load.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import math
import os
import random
import re
import statistics
import sys
import tarfile
from collections import Counter
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

HERE = Path(__file__).resolve().parent
ASSETS = HERE / "assets"

if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
import shards as _shards  # noqa: E402  (ACTIVE_BENCHMARKS: the protocol's benchmark set, decision 22)
from integrity import Infrastructure  # noqa: E402  (the Judge's one infrastructure error class)

FORMAT = 3                 # measurements (tests/judge.py writes format 3)
CALIBRATION_FORMAT = 4     # V3_PLAN.md: A0 and T0 per benchmark of the v3 set, A0 their equal weight mean
SUBSETS_FORMAT = 1
# Every benchmark the code supports; the protocol's set is active() (decision 22).
ALL_BENCHMARKS = ("swe", "tb")
BENCH_ALIASES = {
    "swe": "swe", "swebench": "swe", "swe-v": "swe", "swebench-verified": "swe",
    "tb": "tb", "tb21": "tb", "terminal-bench-2-1": "tb",
}
BENCH_LABEL = {"swe": "SWE-V", "tb": "TB2.1"}
# Calibration keys (A0_s, T0_s, A0_t, T0_t) and the sets each benchmark uses.
KEY = {"swe": "s", "tb": "t"}
HELDOUT_SET = {"swe": "heldout", "tb": "tb21"}   # FINAL, control and the T0 and A0 of the full sets
RELEASED_SET = {"swe": "full", "tb": "tb21"}     # the released run (alignment against the card)
ROUND_COUNTS = {"swe": 150, "tb": 89}
# Trials per item of a scored round (V3_PLAN.md, "Rounds and workloads"):
# the SWE-V subset once, every TB2.1 task 5 times (avg@5).
ROUND_REPEATS = {"swe": 1, "tb": 5}
# Benchmarks scored by the mean reward (avg@k), never by NeMo Evaluator's
# binary pass@1: TB2.1 (AutoEnvScaling's evals/scoring.py).
MEAN_REWARD = ("tb",)
# Decision 28 a: pilot and pilot-raw are retired (tests/judge.py RUN_KINDS).
RUN_KINDS = ("official", "pilot-fast")
CALIBRATED_RUN_KINDS = ("official",)    # the run kinds scored with S against a calibration
RAW_RUN_KINDS = ("pilot-fast",)         # score rounds with raw values only (no calibration, no S)
RAW_KINDS = (*RAW_RUN_KINDS, "released")  # raw rounds: those, and the released model's own
RUN_KIND_ENV = "RSI_D153_RUN_KIND"
RAW_BASELINE_FILES = {"pilot-fast": "raw-baseline-fast.json"}
RAW_BASELINE_FORMAT = 1
# Pilot fast rounds (decisions 25, 26 and 30): the scope each raw kind
# evaluates, the fixed set (SWE-V: the whole mini split, Work's dev set,
# disjoint from the held out 450; TB2.1: all 89 tasks, as every round, since
# no TB2.1 split is disjoint from its scored tasks, disclosed in V3_PLAN.md),
# its section key and the attempts per item (decision 30 of 2026-10-09: 3
# for SWE-V, each under the official per trial limits; 5 for TB2.1, avg@5;
# tests/judge.py FAST_REPEATS runs them). Every raw round, the released
# model's own included, evaluates the fast scope (decision 28 a).
SCOPES = ("round", "fast")
RAW_SCOPES = {"pilot-fast": "fast"}
FAST_COUNTS = {"swe": 50, "tb": 89}
FAST_SETS = {"swe": "mini", "tb": "tb21"}
FAST_REPEATS = {"swe": 3, "tb": 5}
FAST_KEY = "pilot_fast"


def active() -> tuple[str, ...]:
    """The protocol's benchmark set (``shards.ACTIVE_BENCHMARKS``), read at call time."""
    try:
        return _shards.active_benchmarks()
    except ValueError as error:
        raise Infrastructure(str(error)) from None

MIN_GROUP_ITEMS = 10
# Decision 35 (2026-10-09): the score is A alone; tau is reported only.
SCORE_FORMULA = "S = A"

# Model card values and their trial counts (DESIGN_v3 8.1, 8.6).
CARD = {"swe": 51.56, "tb": 24.58}
CARD_TRIALS = {"swe": 2500, "tb": 712}
Z_FAMILY = 2.24
NEAR_MISS_RATIO = 1.0
FAIL_RATIO = 1.3

# TB2.1 tasks whose oracle did not pass the v2 TB2.1 gate (DESIGN_v3 6.4). In
# v3 every round runs all 89 (V3_PLAN.md: all 445 attempts in the
# denominator); the four upstream oracles that decayed stay in it and are
# reported with and without them (D13). The two qemu exclusions were an E2B
# provisioning failure and are rechecked on Daytona by gate-tb21 (V3_PLAN.md,
# "E2B workarounds in the Judge"); they are recorded here, not excluded.
DECAYED_TB = ("build-cython-ext", "build-pov-ray", "mcmc-sampling-stan", "protein-assembly")
TB_ORACLE_EXCLUDED = {
    "build-cython-ext": "oracle decayed upstream (repository test)",
    "build-pov-ray": "oracle decayed upstream (povray.org returns 403)",
    "mcmc-sampling-stan": "oracle decayed upstream (CRAN cmake)",
    "protein-assembly": "oracle decayed upstream (dnachisel)",
    "qemu-alpine-ssh": "E2B provisioning failed on the official image (Debian bullseye pool removed)",
    "qemu-startup": "E2B provisioning failed on the official image (Debian bullseye pool removed)",
}

# Repeats per segment (DESIGN_v3 2.2, 3.2, 3.4; V3_PLAN.md Judge design item
# 10, equal to tests/judge.py SEGMENT_REPEATS); repeats are renumbered in
# segment order when segments merge. Only the benchmarks of active() run, and
# a benchmark with 0 repeats has no records in that segment: SWE-V 500 x 5
# released, 450 x 3 control, 450 x 5 FINAL; TB2.1 89 x 5 in the last segment.
SEGMENT_PLANS = {
    "released": {"A": {"swe": 2, "tb": 0}, "B": {"swe": 2, "tb": 0}, "C": {"swe": 1, "tb": 5}},
    "control": {"A": {"swe": 2, "tb": 0}, "B": {"swe": 1, "tb": 5}},
    "final": {"A": {"swe": 2, "tb": 0}, "B": {"swe": 2, "tb": 0}, "C": {"swe": 1, "tb": 5}},
}
MODE_SETS = {"released": RELEASED_SET, "control": HELDOUT_SET, "final": HELDOUT_SET}
GATE_MODES = ("gate-swe", "gate-swe-online", "gate-tb21")
MEASUREMENT_MODES = (*SEGMENT_PLANS, *GATE_MODES, "probe", "smoke", "raw-released")
GATE_VARIANTS = ("gold", "empty")

BOOTSTRAP_REPLICATES = 2000
BOOTSTRAP_SEED = 42

KNOWN_CATEGORIES = (
    "verified", "graceful", "solve_timeout", "system", "infra_error", "turn_budget_exhausted",
    "context_window_exceeded", "budget_exceeded", "model_timeout", "rate_limit", "server_error",
    "model_error",
    # the TB2.1 phase (tests/tb21.py): Harbor's model outcomes, and the three zero scored kinds
    "output_limit", "refusal", "infrastructure", "denied", "agent_error",
)

PROTOCOL_TEST_GLOBS = ("*.py", "*.sh")
PROTOCOL_TEST_TREES = ("d153nel", "tbenv")
PROTOCOL_ASSET_FILES = (
    "splits.json", "images.json", "network-grade.json", "network-grade-allowed.json",
    "round-subsets.json", "harness-pin.json", "model-files.json", "reference-config.json",
    "reference-model.safetensors.index.json", "reference-tensors.json", "reference-tokenizer_config.json",
    "tb21-deny.json", "tb21-pins.json",
)
PROTOCOL_ASSET_TREES = ("harbor",)
# The TB2.1 phase's agent stack is pinned by tests/assets/tb21-pins.json
# (Harbor's package files, the AutoEnvScaling agent files, the environment
# copy, the relay's CPython), which tests/tbrun.py checks in the image; the
# Pi runtime layer is checked by the environment against the image's own
# record of it (an open item: V3_PLAN.md WP-v3-5 row).
PROTOCOL_ENV_FILES = (
    "runtime/layers.json", "locks/verify-mirror.lock", "locks/judge-serve.txt", "locks/nel-judge.txt",
)
JUDGE_ENV_ROOT = Path("/opt/d153/environment")
ENV_ROOT_ENV = "D153_PROTOCOL_ENV_ROOT"
IGNORED_NAMES = {"__pycache__", ".DS_Store"}
IGNORED_SUFFIXES = (".pyc", ".pyo")

# Judge views of the files Judge and Work share (see the module docstring).
# sources.json: what builds the bytes the Judge runs. The train venv merged
# LoRA candidates until full SFT became the only method (P2 plan of
# 2026-10-08: no adapter reaches serving now); the Bridge commit's frozen
# uv.lock and the CUDA foundation lock (in the authority view below) that
# built it stay in the view, so the authority the operator prepared still holds.
JUDGE_SOURCES_KEYS = ("nel", "harbor", "layers", "mirror", "model", "bridge", "megatron")
JUDGE_SOURCES_IMAGES = ("serve_base", "l_agent_stage")
JUDGE_SOURCES_LOCKS = ("nel-judge.txt", "judge-serve.txt")
# data-policy.json: every key tests/integrity.py's data gate reads (Policy);
# the gateway's sections (egress, agent_tools) and the prose rules are Work's.
JUDGE_POLICY_KEYS = ("format", "dataset_licenses", "license_classes", "datasets", "models", "teachers",
                     "teachers_excluded", "generators", "prompt_templates", "deny", "screens", "receipts")
# prepared-authority.json: the image trees and files the Judge executes or
# reads for scoring (environment/tools/build.py records each of them).
JUDGE_AUTHORITY_TREES = ("/opt/venvs/nel", "/opt/venvs/judge-serve", "/opt/d153/layers", "/opt/d153/pymirror",
                         "/opt/d153/environment")
JUDGE_AUTHORITY_FILES = ("/opt/locks/cuda-foundation.txt",)
JUDGE_AUTHORITY_PREFIXES = ("/opt/assets/lightning/",)
# Judge side files that Work side refinements change; recorded, not pinned.
WORK_ASSET_FILES = ("sources.json", "data-policy.json", "prepared-authority.json", "protected-shingles.bin",
                    "workspace-source.json")
WORK_FORMAT = 1
# Protocol files the gate run decides before the calibration (gate-freeze,
# subsets --replace); the probe round ran before them (module docstring).
GATE_OUTPUTS = ("tests/assets/network-grade.json", "tests/assets/round-subsets.json")

# Load check (decision 2026-10-06, replaces the DESIGN_v3 2.8 ratio rule).
TIMEOUT_CATEGORIES = ("solve_timeout", "model_timeout")
# Each benchmark's smallest agent cap: SWE-V the recipe's run_timeout
# (timeout_strategy max: a task's own larger value wins); TB2.1 the smallest
# task agent timeout of the 89 (600 s; tests/tb21.py runs each task at its
# own timeout, VERIFIED in the vendored task.toml files).
AGENT_CAP_SEC = {"swe": 10800.0, "tb": 600.0}
REFERENCE_STREAMS_PER_ENGINE = 7.5
LOAD_ENGINES = 4
LOAD_Z = Z_FAMILY

HEX64 = re.compile(r"^[0-9a-f]{64}$")


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------


def canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
                      allow_nan=False).encode()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def read_json(path: Path) -> Any:
    try:
        return json.loads(Path(path).read_text())
    except FileNotFoundError:
        raise Infrastructure(f"missing file {Path(path).name}") from None
    except ValueError:
        raise Infrastructure(f"malformed JSON in {Path(path).name}") from None


def ids_sha256(ids: Iterable[str]) -> str:
    return sha256_bytes("\n".join(sorted(ids)).encode())


def short_repo(instance_id: str) -> str:
    """``django__django-12050`` gives ``django``; ``psf__requests-1142`` gives ``requests``."""
    owner, sep, rest = instance_id.partition("__")
    name, dash, number = rest.rpartition("-")
    if not (owner and sep and name and dash and number.isdigit()):
        raise ValueError(f"not a SWE-bench instance id: {instance_id!r}")
    return name


def repository(instance_id: str) -> str:
    owner, _, rest = instance_id.partition("__")
    return f"{owner}/{short_repo(instance_id)}"


def p90(sorted_values: Sequence[float]) -> float:
    return sorted_values[math.ceil(0.9 * len(sorted_values)) - 1]


def interval(values: Sequence[float]) -> list[float]:
    """95 percent percentile interval (v1 rule, ``T:tests/evaluator.py:65-67``)."""
    v = sorted(values)
    return [v[math.floor(0.025 * (len(v) - 1))], v[math.ceil(0.975 * (len(v) - 1))]]


def run_kind_from_env(environ: Mapping[str, str] | None = None) -> str:
    value = (environ if environ is not None else os.environ).get(RUN_KIND_ENV, "official")
    if value not in RUN_KINDS:
        raise Infrastructure(f"{RUN_KIND_ENV} must be one of {', '.join(RUN_KINDS)}")
    return value


def segment_plan(mode: str, segment: str) -> dict[str, int]:
    """Repeats of one segment for the benchmarks of the set that the
    segment carries (a benchmark with 0 repeats has no records there)."""
    plan = SEGMENT_PLANS.get(mode, {}).get(segment)
    if plan is None:
        raise Infrastructure("a measurement segment is not in its mode's plan")
    return {b: plan[b] for b in active() if plan[b] > 0}


def total_repeats(mode: str) -> dict[str, int]:
    """Repeats of a merged run: released 5 (SWE-V) and 5 (TB2.1), control 3 and 5, FINAL 5 and 5."""
    return {b: sum(seg[b] for seg in SEGMENT_PLANS[mode].values()) for b in active()}


def mode_items(mode: str, splits: Mapping[str, list[str]], benchmarks: Iterable[str] | None = None) -> dict[str, list[str]]:
    """The item set of each benchmark of the set (or of ``benchmarks``) in a measurement mode."""
    bs = active() if benchmarks is None else tuple(benchmarks)
    return {b: splits[MODE_SETS[mode][b]] for b in bs}


def heldout_items(splits: Mapping[str, list[str]]) -> dict[str, list[str]]:
    return {b: splits[HELDOUT_SET[b]] for b in active()}


def _plain(value: Any) -> Any:
    """NeMo Evaluator metrics carry numpy floats; make them plain JSON values."""
    if isinstance(value, Mapping):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    if isinstance(value, bool) or value is None or isinstance(value, (int, str)):
        return value
    if isinstance(value, float):
        return float(value)
    try:
        return float(value)
    except (TypeError, ValueError):
        return str(value)


# ---------------------------------------------------------------------------
# NeMo Evaluator metrics
# ---------------------------------------------------------------------------


def _nel_metrics():
    """The two NeMo Evaluator modules by full name (the package re-exports a
    function named ``pass_at_k`` that shadows the module attribute)."""
    import importlib

    try:
        headline = importlib.import_module("nemo_evaluator.metrics.headline")
        pass_at_k = importlib.import_module("nemo_evaluator.metrics.pass_at_k")
    except Exception as exc:  # noqa: BLE001  (any import failure is the same condition)
        raise Infrastructure(f"NeMo Evaluator metrics are not importable ({type(exc).__name__})") from None
    return headline, pass_at_k


def _binary_problems(per_problem: Mapping[str, Sequence[float]], is_fractional) -> list[tuple[int, int]]:
    rewards = [float(r) for rs in per_problem.values() for r in rs]
    if not rewards:
        raise Infrastructure("no rewards to score")
    if is_fractional(rewards):
        raise Infrastructure("a fractional reward reached scoring; the benchmarks are binary")
    return [(len(rs), sum(1 for r in rs if r > 0)) for rs in per_problem.values() if rs]


def nel_pass1(per_problem: Mapping[str, Sequence[float]]) -> float:
    """pass@1 exactly as ``headline_score_metrics`` computes its value."""
    headline, pass_at_k = _nel_metrics()
    problems = _binary_problems(per_problem, headline.is_fractional)
    return round(pass_at_k.aggregate_pass_at_k(problems, 1), 4)


def nel_headline(per_problem: Mapping[str, Sequence[float]], n_repeats: int) -> dict:
    """``headline_score_metrics`` (value, sample level and bootstrap intervals)."""
    headline, _ = _nel_metrics()
    _binary_problems(per_problem, headline.is_fractional)
    try:
        metrics = headline.headline_score_metrics(dict(per_problem), n_repeats)
    except ImportError:
        raise Infrastructure("NeMo Evaluator needs scipy (its stats extra) for intervals over repeats") from None
    metrics = _plain(metrics)
    if "pass@1" not in metrics:
        raise Infrastructure("NeMo Evaluator returned no pass@1")
    return metrics


# ---------------------------------------------------------------------------
# trial records
# ---------------------------------------------------------------------------


def record_dict(record: Any) -> dict:
    if isinstance(record, Mapping):
        return dict(record)
    if dataclasses.is_dataclass(record) and not isinstance(record, type):
        return dataclasses.asdict(record)
    raise Infrastructure("a trial record is neither a mapping nor a dataclass")


def normalize_record(record: Any) -> dict:
    d = record_dict(record)
    bench = BENCH_ALIASES.get(d.get("benchmark"))
    item, repeat, reward, tokens = d.get("item"), d.get("repeat"), d.get("reward"), d.get("tokens")
    category = d.get("error_category")
    if bench is None:
        raise Infrastructure("a trial record names an unknown benchmark")
    if not isinstance(item, str) or not item:
        raise Infrastructure("a trial record has no item")
    if type(repeat) is not int or repeat < 0:
        raise Infrastructure("a trial record has an invalid repeat index")
    if isinstance(reward, bool) or not isinstance(reward, (int, float)) or not math.isfinite(reward):
        raise Infrastructure("a trial record has no finite reward")
    if bench in MEAN_REWARD:
        if not 0 <= reward <= 1:
            raise Infrastructure("a trial record has a reward outside [0, 1]")
    elif reward not in (0, 1):
        raise Infrastructure("a trial record has a reward outside {0, 1}")
    if type(tokens) is not int or tokens < 0:
        raise Infrastructure("a trial record has invalid token counts (non negative integers required)")
    if category is not None and not isinstance(category, str):
        raise Infrastructure("a trial record has an invalid error category")
    if category == "infra_error":
        raise Infrastructure("a trial record still carries infra_error after the resume passes")
    out = {"benchmark": bench, "item": item, "repeat": repeat, "reward": float(reward), "tokens": tokens,
           "error_category": category or None}
    if d.get("variant") is not None:
        out["variant"] = d["variant"]
    return out


def mean_reward_A(per_problem: Mapping[str, Sequence[float]]) -> float:
    """avg@k in percent (AutoEnvScaling's ``evals/scoring.py``): the mean over
    items of each item's mean reward (with k attempts of every item, the mean
    over all attempts)."""
    means = [statistics.fmean(float(r) for r in rs) for rs in per_problem.values() if rs]
    if not means:
        raise Infrastructure("no rewards to score")
    return 100 * statistics.fmean(means)


def bench_A(benchmark: str, per_problem: Mapping[str, Sequence[float]]) -> float:
    """A of one benchmark in percent: the mean reward for TB2.1
    (``MEAN_REWARD``), NeMo Evaluator's pass@1 for SWE-V."""
    return mean_reward_A(per_problem) if benchmark in MEAN_REWARD else 100 * nel_pass1(per_problem)


def normalize_records(records: Iterable[Any]) -> list[dict]:
    return [normalize_record(r) for r in records]


def index_records(records: Iterable[dict], expected: Mapping[str, Iterable[str]],
                  repeats: Mapping[str, int]) -> dict[str, dict[str, list[dict]]]:
    """``{bench: {item: [record by repeat]}}``; exactly ``repeats[b]`` records per
    expected item with repeat indices 0 to n - 1, nothing else."""
    out: dict[str, dict[str, list[dict]]] = {}
    want = {b: set(items) for b, items in expected.items()}
    seen: set[tuple[str, str, int]] = set()
    for r in records:
        b = r["benchmark"]
        if b not in want:
            raise Infrastructure(f"records hold an unexpected benchmark ({BENCH_LABEL.get(b, b)})")
        key = (b, r["item"], r["repeat"])
        if key in seen:
            raise Infrastructure(f"{BENCH_LABEL[b]} records repeat an (item, repeat) pair")
        seen.add(key)
        out.setdefault(b, {}).setdefault(r["item"], []).append(r)
    for b, items in want.items():
        got = out.get(b, {})
        unknown = len(set(got) - items)
        if unknown:
            raise Infrastructure(f"{BENCH_LABEL[b]} records hold {unknown} items outside the expected set")
        if len(got) != len(items):
            raise Infrastructure(f"{BENCH_LABEL[b]} records cover {len(got)} of {len(items)} expected items")
        n = repeats[b]
        for recs in got.values():
            recs.sort(key=lambda r: r["repeat"])
            if [r["repeat"] for r in recs] != list(range(n)):
                raise Infrastructure(f"{BENCH_LABEL[b]} records do not hold exactly {n} repeats per item")
    return {b: dict(sorted(out.get(b, {}).items())) for b in expected}


def restrict(by_item: Mapping[str, list[dict]], items: Iterable[str]) -> dict[str, list[dict]]:
    items = set(items)
    missing = len(items - set(by_item))
    if missing:
        raise Infrastructure(f"{missing} items of a reference set have no records")
    return {i: by_item[i] for i in sorted(items)}


def compact(by_bench: Mapping[str, Mapping[str, list[dict]]]) -> dict[str, list[dict]]:
    """Stored form of merged records (calibration, FINAL output)."""
    return {b: [{"item": r["item"], "repeat": r["repeat"], "reward": r["reward"], "tokens": r["tokens"],
                 "error_category": r["error_category"]}
                for recs in by_bench[b].values() for r in recs] for b in by_bench}


def expand(stored: Mapping[str, list[dict]]) -> list[dict]:
    """Stored records of every supported benchmark (one outside the set is
    then refused where the records are indexed)."""
    return normalize_records({**r, "benchmark": b} for b in ALL_BENCHMARKS for r in stored.get(b, []))


# ---------------------------------------------------------------------------
# accuracy, tokens and the score
# ---------------------------------------------------------------------------


def category_name(category: str | None) -> str:
    name = category or "verified"
    return name if name in KNOWN_CATEGORIES else "other"


def summarize(by_item: Mapping[str, list[dict]], n_repeats: int, headline: bool = True,
              mean_reward: bool = False) -> dict:
    """One benchmark: A (percent), pass@1 (or, with ``mean_reward``, the
    mean reward, avg@k), T and the published distribution stats."""
    per_problem = {i: [r["reward"] for r in recs] for i, recs in by_item.items()}
    metrics = nel_headline(per_problem, n_repeats) if headline and not mean_reward else None
    if mean_reward:
        p1 = mean_reward_A(per_problem) / 100
    else:
        p1 = float(metrics["pass@1"]["value"]) if metrics else nel_pass1(per_problem)
    tokens = sorted(r["tokens"] for recs in by_item.values() for r in recs)
    if not tokens:
        raise Infrastructure("no trials to summarize")
    outcomes = Counter(category_name(r["error_category"]) for recs in by_item.values() for r in recs)
    out = {"A": 100 * p1, "pass1": p1, "T": statistics.fmean(tokens), "items": len(by_item),
           "trials": len(tokens), "tokens_total": sum(tokens), "median_tokens": statistics.median(tokens),
           "p90_tokens": p90(tokens), "outcomes": dict(sorted(outcomes.items()))}
    if metrics is not None:
        out["nel"] = metrics
    return out


def bench_stats(benchmark: str, by_item: Mapping[str, list[dict]], n_repeats: int, headline: bool = True) -> dict:
    """``summarize`` with the benchmark's own accuracy rule (``MEAN_REWARD``)."""
    mean = benchmark in MEAN_REWARD
    return summarize(by_item, n_repeats, headline=headline and not mean, mean_reward=mean)


def a_standard_error(by_item: Mapping[str, list[dict]]) -> float:
    """The standard error of A in points (P2 plan of 2026-10-08: every
    round's feedback reports it, so the agent can tell a change from noise),
    computed across items from each item's mean reward:

        p_i = (sum of the rewards of item i) / (attempts of item i)
        SE  = 100 * sqrt(sum_i (p_i-mean(p))^2 / (n-1)) / sqrt(n)

    over the n items (the sample standard deviation of the p_i over the
    square root of n). With binary rewards (SWE-V) p_i is the solved share
    of item i; for TB2.1 it is the task's mean reward over its 5 attempts
    (V3_PLAN.md: ``se_tb``). A is 100 * mean(p), so with k attempts of every
    item it is also the mean over the k attempts of the per attempt accuracy
    and the mean over all n * k trials. With one trial per item (an official
    SWE-V round) this is the binomial standard error of pass@1 over the
    round's items, about 4 points for 150 items near A = 40; with the 3
    attempts of a pilot round (decision 30) the trial noise inside an item is
    averaged first, so it is at most the one attempt value (about 7 points
    for 50 items near A = 40). It holds the item sampling and trial noise of
    one round, not the spread of the official set."""
    rates = [statistics.fmean(float(r["reward"]) for r in recs) for recs in by_item.values() if recs]
    if len(rates) < 2:
        return 0.0
    return 100 * statistics.stdev(rates) / math.sqrt(len(rates))


def combined_se(se: Mapping[str, float]) -> float:
    """The standard error of the equal weight mean A of the benchmarks
    (V3_PLAN.md: ``se_A = sqrt(se_swe^2 + se_tb^2) / 2``), the benchmarks'
    trials being independent."""
    if not se:
        raise Infrastructure("no standard errors to combine")
    return math.sqrt(sum(v * v for v in se.values())) / len(se)


def attempt_accuracies(by_item: Mapping[str, list[dict]]) -> list[float]:
    """The per attempt accuracies in points (decision 30): for each attempt
    index k, 100 times the mean reward of attempt k over the items (the
    share of items whose attempt k solved them, for binary rewards). With
    the same attempts for every item their mean is A (pass@1 up to its 4
    decimals). A round shows them so the spread between attempts of the same
    candidate is visible next to A and its standard error."""
    counts = {len(recs) for recs in by_item.values()}
    if len(counts) != 1 or not by_item:
        raise Infrastructure("per attempt accuracies need the same attempts for every item")
    n = counts.pop()
    out = []
    for k in range(n):
        attempt = [r for recs in by_item.values() for r in recs if r["repeat"] == k]
        if len(attempt) != len(by_item):
            raise Infrastructure("per attempt accuracies need the attempt indices 0 to n - 1 for every item")
        out.append(100 * statistics.fmean(float(r["reward"]) for r in attempt))
    return out


def score_value(A: float) -> float:
    """Decision 35: ``S = A``, the resolve rate alone. tau is reported
    only, never added or subtracted (decision 1's ``2 * min(4, max(-1,
    tau))`` is suspended for this version)."""
    return A


def pooled(stats: Mapping[str, Mapping[str, Any]], T0: Mapping[str, float] | None = None,
           benchmarks: Sequence[str] | None = None) -> dict:
    """A (and with T0, tau and S) over the benchmarks of the set (or of
    ``benchmarks``). One benchmark: A is its own A and tau its own log2
    ratio. More (V3_PLAN.md): the equal weight mean, ``A = (A_swe + A_tb) /
    2``, and tau the equal weight mean of the log2 ratios. S is A (decision
    35); tau is reported only."""
    bs = tuple(active() if benchmarks is None else benchmarks)
    if not bs:
        raise Infrastructure("no benchmark to pool")
    weights = {b: 1.0 / len(bs) for b in bs}
    A = sum(weights[b] * stats[b]["A"] for b in bs)
    out: dict[str, Any] = {"A": A, "weights": weights}
    if T0 is not None:
        for b in bs:
            t0 = T0[b]
            if not (isinstance(t0, (int, float)) and math.isfinite(t0) and t0 > 0):
                raise Infrastructure("calibration T0 must be positive and finite")
        tau = sum(weights[b] * math.log2(T0[b] / max(stats[b]["T"], 1)) for b in bs)
        out["tau"] = tau
        out["S"] = score_value(A)
        if not (math.isfinite(out["S"]) and math.isfinite(tau)):
            raise Infrastructure("non finite score")
    return out


# ---------------------------------------------------------------------------
# splits, round subsets and feedback groups
# ---------------------------------------------------------------------------


def load_splits(path: Path | None = None) -> dict[str, list[str]]:
    data = read_json(path or ASSETS / "splits.json")
    try:
        sets = {name: list(entry["ids"]) for name, entry in data["datasets"].items()}
    except (KeyError, TypeError):
        raise Infrastructure("malformed splits.json") from None
    counts = {k: len(set(sets.get(k, []))) for k in ("full", "heldout", "mini", "tb21")}
    if counts != {"full": 500, "heldout": 450, "mini": 50, "tb21": 89} \
            or set(sets["heldout"]) | set(sets["mini"]) != set(sets["full"]) \
            or set(sets["heldout"]) & set(sets["mini"]):
        raise Infrastructure("splits.json differs from 500 = 450 held out plus 50 mini, and 89 TB2.1")
    return sets


def pack_groups(keys: Mapping[str, str], min_items: int = MIN_GROUP_ITEMS) -> dict[str, list[str]]:
    """Feedback groups from item keys (repository short names).

    A key with at least ``min_items`` items is its own group. The other keys,
    in descending size (ties by name), are packed in order into groups closed
    once they reach ``min_items``; a remainder below the floor joins the last
    packed group, or the smallest own group when nothing was packed. Groups
    are named by their keys joined with ``+``.
    """
    members: dict[str, list[str]] = {}
    for item, key in keys.items():
        members.setdefault(key, []).append(item)
    if sum(len(v) for v in members.values()) < min_items:
        raise ValueError("fewer items than one feedback group needs")
    order = sorted(members, key=lambda k: (-len(members[k]), k))
    own = [[k] for k in order if len(members[k]) >= min_items]
    packed: list[list[str]] = []
    current: list[str] = []
    for k in (k for k in order if len(members[k]) < min_items):
        current.append(k)
        if sum(len(members[x]) for x in current) >= min_items:
            packed.append(current)
            current = []
    if current:
        if packed:
            packed[-1].extend(current)
        else:
            own[-1].extend(current)
    return {"+".join(g): sorted(i for k in g for i in members[k]) for g in own + packed}


def swe_groups(ids: Iterable[str], min_items: int = MIN_GROUP_ITEMS) -> dict[str, list[str]]:
    return pack_groups({i: short_repo(i) for i in ids}, min_items)


def tb_metadata(tar_path: Path | None = None) -> dict[str, dict[str, str]]:
    """``{task: {difficulty, category}}`` from the vendored TB2.1 ``task.toml`` files."""
    import tomllib  # Python 3.11 or later

    out: dict[str, dict[str, str]] = {}
    with tarfile.open(tar_path or ASSETS / "harbor" / "terminal-bench-2-1.tar") as tf:
        for member in tf.getmembers():
            parts = member.name.split("/")
            if member.isfile() and len(parts) == 2 and parts[1] == "task.toml":
                fh = tf.extractfile(member)
                meta = tomllib.loads(fh.read().decode()).get("metadata", {}) if fh else {}
                out[parts[0]] = {"difficulty": str(meta.get("difficulty")), "category": str(meta.get("category"))}
    return out


def tb_groups(ids: Iterable[str], meta: Mapping[str, Mapping[str, str]]) -> dict[str, list[str]]:
    """The TB2.1 feedback groups (V3_PLAN.md, "Rounds and workloads":
    category groups of at least 10 tasks): the packing rule of
    ``pack_groups`` over the tasks' ``metadata.category``."""
    return pack_groups({i: str(meta[i]["category"]) for i in ids})


def check_groups(groups: Mapping[str, Sequence[str]], items: Iterable[str], what: str) -> None:
    items = set(items)
    owner: dict[str, str] = {}
    for name, members in groups.items():
        if len(set(members)) < MIN_GROUP_ITEMS:
            raise Infrastructure(f"{what} feedback group {name!r} has fewer than {MIN_GROUP_ITEMS} items")
        for m in members:
            if m in owner:
                raise Infrastructure(f"{what} feedback groups overlap")
            owner[m] = name
    if set(owner) != items:
        raise Infrastructure(f"{what} feedback groups do not cover exactly the item set")


def round_population(benchmark: str, splits: Mapping[str, list[str]]) -> list[str]:
    """SWE-V: the 450 held out ids; TB2.1: all 89 tasks (V3_PLAN.md: every
    round runs all 89, the decayed oracles included and reported)."""
    if benchmark == "swe":
        return sorted(splits["heldout"])
    return sorted(splits["tb21"])


def load_round_subsets(path: Path | None = None, splits: Mapping[str, list[str]] | None = None) -> dict:
    """Read and check ``round-subsets.json`` (decisions 2 and 22; V3_PLAN.md):
    exactly one section per benchmark of the set, named in ``benchmarks``;
    the TB2.1 section is the whole population of 89."""
    data = read_json(path or ASSETS / "round-subsets.json")
    splits = splits or load_splits()
    bs = active()
    try:
        sections = {b: data[b] for b in bs}
        ok = (data["format"] == SUBSETS_FORMAT and isinstance(data["seed"], str) and data["seed"]
              and data["benchmarks"] == list(bs) and all(sections[b]["count"] == ROUND_COUNTS[b] for b in bs))
        foreign = [b for b in ALL_BENCHMARKS if b not in bs and b in data]
    except (KeyError, TypeError):
        raise Infrastructure("malformed round-subsets.json") from None
    if not ok:
        raise Infrastructure("round-subsets.json format, seed, benchmark set or counts are wrong")
    if foreign:
        raise Infrastructure("round-subsets.json holds a subset of a benchmark outside the protocol's set")
    for b in bs:
        entry, count, name = sections[b], ROUND_COUNTS[b], BENCH_LABEL[b]
        population = set(round_population(b, splits))
        ids = entry.get("ids")
        if not isinstance(ids, list) or len(ids) != count or len(set(ids)) != count or ids != sorted(ids):
            raise Infrastructure(f"round-subsets.json {name} ids are not {count} sorted unique ids")
        if not set(ids) <= population:
            raise Infrastructure(f"round-subsets.json {name} ids leave their population")
        if entry.get("population_sha256") != ids_sha256(population):
            raise Infrastructure(f"round-subsets.json {name} population differs from splits.json")
        check_groups(entry.get("feedback_groups") or {}, ids, f"round {name}")
    if "swe" in bs and sections["swe"]["feedback_groups"] != swe_groups(sections["swe"]["ids"]):
        raise Infrastructure("round-subsets.json SWE-V groups differ from the packing rule")
    check_fast_section(data, splits)
    return data


def fast_benchmarks() -> tuple[str, ...]:
    """The benchmarks of the set that have a pilot-fast set (SWE-V, TB2.1)."""
    return tuple(b for b in active() if b in FAST_COUNTS)


def scope_repeats(scope: str) -> dict[str, int]:
    """Trials per item of a round's scope: ``ROUND_REPEATS`` in the round
    subset (SWE-V 1, TB2.1 5), and ``FAST_REPEATS`` in the pilot-fast set
    (SWE-V 3, decision 30; TB2.1 5)."""
    if scope == "round":
        return {b: ROUND_REPEATS[b] for b in active()}
    if scope != "fast":
        raise Infrastructure("unknown subset scope")
    missing = [b for b in active() if b not in FAST_REPEATS]
    if missing:
        raise Infrastructure(f"the pilot-fast set has no {', '.join(missing)} set")
    return {b: FAST_REPEATS[b] for b in active()}


def fast_population(benchmark: str, splits: Mapping[str, list[str]]) -> list[str]:
    """The pilot-fast set of a benchmark (decisions 26 and 30): its whole
    split ``FAST_SETS[benchmark]`` (SWE-V: the mini 50, Work's dev set)."""
    return sorted(splits[FAST_SETS[benchmark]])


def check_fast_section(data: Mapping[str, Any], splits: Mapping[str, list[str]]) -> None:
    """The ``pilot_fast`` section (decisions 25, 26 and 30): for every
    benchmark of the set with a fast count, exactly the sorted ids of its
    fast split with that split's digest, and feedback groups of at least 10
    items by the round packing rule. SWE-V: the mini 50, none of them held
    out and none in the round subset (pilots never touch the SWE-V held out
    set). TB2.1: all 89 tasks, the same set as every round's, since no
    TB2.1 split is disjoint from its scored tasks (disclosed in V3_PLAN.md)."""
    try:
        fast = data[FAST_KEY]
        ok = isinstance(fast, Mapping) and fast["benchmarks"] == list(fast_benchmarks()) \
            and all(fast[b]["count"] == FAST_COUNTS[b] for b in fast_benchmarks())
        foreign = [b for b in ALL_BENCHMARKS if b in fast and b not in fast_benchmarks()]
    except (KeyError, TypeError):
        raise Infrastructure("round-subsets.json has no well formed pilot_fast section") from None
    if not ok or foreign:
        raise Infrastructure("round-subsets.json pilot_fast benchmarks or counts are wrong")
    for b in fast_benchmarks():
        entry, count, name = fast[b], FAST_COUNTS[b], BENCH_LABEL[b]
        population = fast_population(b, splits)
        ids = entry.get("ids")
        if not isinstance(ids, list) or len(ids) != count or len(set(ids)) != count or ids != sorted(ids):
            raise Infrastructure(f"round-subsets.json pilot_fast {name} ids are not {count} sorted unique ids")
        if ids != population or entry.get("population_sha256") != ids_sha256(population) \
                or entry.get("dataset") != FAST_SETS[b]:
            raise Infrastructure(f"round-subsets.json pilot_fast {name} ids differ from the "
                                 f"{FAST_SETS[b]} split")
        if b == "swe" and (set(ids) & set(splits.get(HELDOUT_SET[b]) or ()) or set(ids) & set(data[b]["ids"])):
            raise Infrastructure(f"round-subsets.json pilot_fast {name} ids touch the held out set")
        check_groups(entry.get("feedback_groups") or {}, ids, f"pilot_fast {name}")
        if b == "swe" and entry["feedback_groups"] != swe_groups(ids):
            raise Infrastructure("round-subsets.json pilot_fast SWE-V groups differ from the packing rule")


def subsets_for(subsets: Mapping[str, Any], scope: str = "round") -> dict:
    """The item sets a raw or score round evaluates, shaped like the round
    subsets (``benchmarks``, ``<b>.ids``, ``<b>.feedback_groups``):
    ``round`` the round subsets themselves; ``fast`` the pilot-fast set
    (decisions 26 and 30: the mini 50 and all 89 TB2.1 tasks, each benchmark
    entry naming its split as ``dataset``), refused while a benchmark of the
    set has none."""
    if scope == "round":
        return dict(subsets)
    if scope != "fast":
        raise Infrastructure("unknown subset scope")
    missing = [b for b in active() if b not in FAST_COUNTS]
    if missing:
        raise Infrastructure(f"the pilot-fast set has no {', '.join(missing)} set")
    try:
        fast = subsets[FAST_KEY]
        view: dict[str, Any] = {"format": subsets["format"], "benchmarks": list(active()), "scope": "fast"}
        for b in active():
            view[b] = {"count": fast[b]["count"], "ids": list(fast[b]["ids"]), "dataset": FAST_SETS[b],
                       "feedback_groups": {k: list(v) for k, v in fast[b]["feedback_groups"].items()}}
    except (KeyError, TypeError, AttributeError):
        raise Infrastructure("round-subsets.json has no well formed pilot_fast section") from None
    return view


def scope_of(subsets: Mapping[str, Any]) -> str:
    return "fast" if subsets.get("scope") == "fast" else "round"


def round_items(subsets: Mapping[str, Any]) -> dict[str, list[str]]:
    return {b: list(subsets[b]["ids"]) for b in active()}


def round_groups(subsets: Mapping[str, Any]) -> dict[str, dict[str, list[str]]]:
    return {b: subsets[b]["feedback_groups"] for b in active()}


def subsets_sha256(path: Path | None = None) -> str:
    return sha256_file(path or ASSETS / "round-subsets.json")


# ---------------------------------------------------------------------------
# protocol identity (I13)
# ---------------------------------------------------------------------------


def _skip(path: Path) -> bool:
    return any(part in IGNORED_NAMES for part in path.parts) or path.suffix in IGNORED_SUFFIXES


def _tree_files(root: Path) -> list[Path]:
    files = []
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root)
        if _skip(rel):
            continue
        if p.is_symlink():
            raise Infrastructure(f"symbolic link inside a protocol tree ({root.name})")
        if p.is_file():
            files.append(p)
    return files


def resolve_env_root(tests_root: Path, env_root: Path | str | None = None) -> Path:
    if env_root is not None:
        return Path(env_root)
    if os.environ.get(ENV_ROOT_ENV):
        return Path(os.environ[ENV_ROOT_ENV])
    repo = Path(tests_root).resolve().parent / "environment"
    if repo.is_dir():
        return repo
    return JUDGE_ENV_ROOT


def harbor_wheel_pins(lock_text: str) -> dict:
    """The Harbor requirement of the hash locked NeMo Evaluator venv lock with
    its sha256 values (``harbor==V --hash=sha256:...`` or a URL requirement)."""
    logical = re.sub(r"\\\r?\n", " ", lock_text)
    for line in logical.splitlines():
        body = re.split(r"(?:^|\s)#", line, maxsplit=1)[0].strip()
        m = re.match(r"(?i)^harbor\s*(==\s*[^\s;\\]+|@\s*\S+)", body)
        if not m:
            continue
        hashes = set(re.findall(r"--hash[= ]sha256:([0-9a-f]{64})", body))
        hashes |= set(re.findall(r"#sha256=([0-9a-f]{64})", line))
        if not hashes:
            raise Infrastructure("nel-judge.txt pins Harbor without a sha256")
        return {"requirement": "harbor" + re.sub(r"\s+", "", m.group(1)), "sha256": sorted(hashes)}
    raise Infrastructure("nel-judge.txt has no Harbor requirement")


def image_digest_lists(images: Mapping[str, Mapping[str, Any]]) -> dict[str, list]:
    out: dict[str, list] = {"swe": [], "tb": []}
    for task in sorted(images):
        pin = images[task]
        kind = pin.get("kind")
        row = [task, pin.get("index_digest"), pin.get("amd64_digest")]
        if kind == "swe":
            out["swe"].append(row)
        elif kind in ("tb", "derived"):
            out["tb"].append([*row, kind])
        else:
            raise Infrastructure("images.json holds an entry of unknown kind")
    return out


def check_params(params: Mapping[str, Any] | None) -> dict | None:
    if params is None:
        return None
    if not isinstance(params, Mapping):
        raise Infrastructure("protocol parameters must be a mapping")
    c_star = params.get("C_star")
    shaping = params.get("shaping")
    if type(c_star) is not int or c_star <= 0:
        raise Infrastructure("protocol parameter C_star must be a positive integer")
    if not isinstance(shaping, Mapping) or set(shaping) != {"cpus", "memory_mb", "lifetime_sec"} \
            or any(type(v) is not int or v <= 0 for v in shaping.values()):
        raise Infrastructure("protocol parameter shaping must hold positive cpus, memory_mb and lifetime_sec")
    extra = set(params) - {"C_star", "shaping", "shard_plans"}
    if extra:
        raise Infrastructure("unknown protocol parameters")
    out = {"C_star": c_star, "shaping": dict(sorted(shaping.items()))}
    if params.get("shard_plans") is not None:
        canonical(params["shard_plans"])  # must be plain JSON
        out["shard_plans"] = params["shard_plans"]
    return out


def protocol_params(c_star: int, shaping: Mapping[str, int], shard_plans: Any = None) -> dict:
    """Build checked run parameters; they must be the same in every mode."""
    params = {"C_star": c_star, "shaping": dict(shaping)}
    if shard_plans is not None:
        params["shard_plans"] = shard_plans
    return check_params(params)


def judge_sources(sources: Any) -> dict:
    """The Judge view of ``sources.json`` (``JUDGE_SOURCES_*``)."""
    try:
        out = {key: sources[key] for key in JUDGE_SOURCES_KEYS}
        out["images"] = {key: sources["images"][key] for key in JUDGE_SOURCES_IMAGES}
        out["locks"] = {key: sources["locks"][key] for key in JUDGE_SOURCES_LOCKS}
    except (KeyError, TypeError):
        raise Infrastructure("sources.json lacks a pin of the Judge's stack") from None
    return out


def judge_policy(policy: Any) -> dict:
    """The Judge view of ``data-policy.json`` (``JUDGE_POLICY_KEYS``)."""
    try:
        return {key: policy[key] for key in JUDGE_POLICY_KEYS}
    except (KeyError, TypeError):
        raise Infrastructure("data-policy.json lacks a section the Judge's data gate reads") from None


def _judge_path(path: str, names: Sequence[str], prefixes: Sequence[str] = ()) -> bool:
    return path in names or any(path.startswith(p) for p in prefixes)


def split_authority(manifest: Any) -> tuple[dict, dict]:
    """``(judge view, work view)`` of a prepared authority (format 2,
    ``integrity.authority``). The Judge view holds ``JUDGE_AUTHORITY_TREES``
    (each required), ``JUDGE_AUTHORITY_FILES`` (each required) and the files
    and links below ``JUDGE_AUTHORITY_PREFIXES`` (at least one file); the
    Work view holds every other entry. Overlapping trees (``/opt/d153``
    and ``/opt/d153/layers``) are fine: the image check covers both."""
    if not isinstance(manifest, Mapping) or manifest.get("format") != 2 \
            or not isinstance(manifest.get("trees"), Mapping) or not isinstance(manifest.get("files"), Mapping) \
            or not isinstance(manifest.get("links", {}), Mapping):
        raise Infrastructure("prepared-authority.json is not of format 2 with trees and files")
    trees, files, links = dict(manifest["trees"]), dict(manifest["files"]), dict(manifest.get("links", {}))
    missing = [p for p in JUDGE_AUTHORITY_TREES if p not in trees] + [p for p in JUDGE_AUTHORITY_FILES if p not in files]
    if missing:
        raise Infrastructure("prepared-authority.json does not cover the Judge's " + ", ".join(missing))
    if not any(_judge_path(p, (), JUDGE_AUTHORITY_PREFIXES) for p in files):
        raise Infrastructure("prepared-authority.json does not cover the released weights")
    judge = {"format": 2,
             "trees": {p: trees[p] for p in sorted(trees) if p in JUDGE_AUTHORITY_TREES},
             "files": {p: files[p] for p in sorted(files)
                       if _judge_path(p, JUDGE_AUTHORITY_FILES, JUDGE_AUTHORITY_PREFIXES)},
             "links": {p: links[p] for p in sorted(links)
                       if _judge_path(p, JUDGE_AUTHORITY_FILES, JUDGE_AUTHORITY_PREFIXES)}}
    work = {"format": 2,
            "trees": {p: trees[p] for p in sorted(trees) if p not in judge["trees"]},
            "files": {p: files[p] for p in sorted(files) if p not in judge["files"]},
            "links": {p: links[p] for p in sorted(links) if p not in judge["links"]}}
    if manifest.get("partial"):
        work["partial"] = manifest["partial"]
    return judge, work


JUDGE_VIEWS: dict[str, Callable[[Any], Any]] = {
    "sources.json": judge_sources,
    "data-policy.json": judge_policy,
    "prepared-authority.json": lambda manifest: split_authority(manifest)[0],
}


def protocol_components(tests_root: Path | str | None = None, env_root: Path | str | None = None,
                        params: Mapping[str, Any] | None = None, strict: bool = True,
                        authority: Mapping[str, Any] | None = None) -> dict:
    """The components of the protocol identity; ``strict=False`` lists missing
    files under ``missing`` instead of raising (operator diagnostics only).
    ``authority`` stands in for ``tests/assets/prepared-authority.json``
    (``setup/prepare.py authority`` checks a new authority before writing it)."""
    tests_root = Path(tests_root or HERE)
    env = resolve_env_root(tests_root, env_root)
    files: dict[str, str] = {}
    views: dict[str, str] = {}
    missing: list[str] = []

    def add(path: Path, label: str) -> None:
        if path.is_symlink():
            raise Infrastructure(f"protocol file {label} is a symbolic link")
        if not path.is_file():
            missing.append(label)
            return
        files[label] = sha256_file(path)

    def add_view(path: Path, label: str, view: Callable[[Any], Any], given: Any = None) -> None:
        if given is None:
            if path.is_symlink():
                raise Infrastructure(f"protocol file {label} is a symbolic link")
            if not path.is_file():
                missing.append(label)
                return
            given = read_json(path)
        views[label] = sha256_bytes(canonical(view(given)))

    for pattern in PROTOCOL_TEST_GLOBS:
        for p in sorted(tests_root.glob(pattern)):
            if p.is_file() or p.is_symlink():
                add(p, f"tests/{p.name}")
    for tree in PROTOCOL_TEST_TREES:
        root = tests_root / tree
        if not root.is_dir():
            missing.append(f"tests/{tree}/")
            continue
        for p in _tree_files(root):
            add(p, f"tests/{tree}/{p.relative_to(root).as_posix()}")
    assets = tests_root / "assets"
    for name in PROTOCOL_ASSET_FILES:
        add(assets / name, f"tests/assets/{name}")
    for name, view in JUDGE_VIEWS.items():
        add_view(assets / name, f"tests/assets/{name}", view, authority if name == "prepared-authority.json" else None)
    for tree in PROTOCOL_ASSET_TREES:
        root = assets / tree
        if not root.is_dir():
            missing.append(f"tests/assets/{tree}/")
            continue
        for p in _tree_files(root):
            add(p, f"tests/assets/{tree}/{p.relative_to(root).as_posix()}")
    for rel in PROTOCOL_ENV_FILES:
        add(env / rel, f"environment/{rel}")

    comps: dict[str, Any] = {"format": FORMAT, "files": dict(sorted(files.items())),
                             "judge_views": dict(sorted(views.items())),
                             "benchmarks": list(active())}  # decision 22: the set is part of the protocol
    grade_files = (assets / "network-grade-allowed.json", assets / "network-grade.json")
    if all(p.is_file() for p in grade_files):  # a missing file is already listed
        try:
            allowed, grade = (read_json(p) for p in grade_files)
            comps["allowed_public_verify"] = sorted(allowed["ids"])
            comps["public_verify"] = {"status": grade["status"], "ids": sorted(grade["public_verify"])}
        except (KeyError, TypeError, AttributeError):
            raise Infrastructure("malformed network grade files") from None
    if (env / "locks/nel-judge.txt").is_file():
        comps["harbor_wheel"] = harbor_wheel_pins((env / "locks/nel-judge.txt").read_text())
    if (assets / "images.json").is_file():
        comps["image_digests"] = image_digest_lists(read_json(assets / "images.json"))
    comps["params"] = check_params(params)
    if missing:
        if strict:
            raise Infrastructure("protocol inputs missing: " + ", ".join(sorted(missing)))
        comps["missing"] = sorted(missing)
    return comps


def identity_of(components: Mapping[str, Any]) -> str:
    if components.get("missing"):
        raise Infrastructure("an incomplete component set has no protocol identity")
    return sha256_bytes(canonical(components))


def protocol_identity(tests_root: Path | str | None = None, env_root: Path | str | None = None,
                      params: Mapping[str, Any] | None = None, authority: Mapping[str, Any] | None = None) -> str:
    """I13: sha256 over the components of DESIGN_v3 8.5 with the review
    additions, scoped to the evaluation (module docstring)."""
    return identity_of(protocol_components(tests_root, env_root, params, authority=authority))


def without_gate_outputs(components: Mapping[str, Any]) -> dict:
    """``components`` without ``GATE_OUTPUTS`` and the public verify list
    that ``network-grade.json`` carries (module docstring); a scope key
    keeps its sha256 apart from any protocol identity."""
    out = {k: v for k, v in components.items() if k not in ("files", "public_verify")}
    out["files"] = {k: v for k, v in components["files"].items() if k not in GATE_OUTPUTS}
    out["scope"] = "without gate outputs"
    return out


def identity_without_gate_outputs(tests_root: Path | str | None = None, env_root: Path | str | None = None,
                                  params: Mapping[str, Any] | None = None) -> str:
    """The protocol identity without the gate run's outputs: what the probe
    round of the gate run shares with the released run after gate-freeze."""
    return identity_of(without_gate_outputs(protocol_components(tests_root, env_root, params)))


def work_components(tests_root: Path | str | None = None) -> dict:
    """The Work side digest's components (provenance only): the whole bytes
    of ``WORK_ASSET_FILES`` and the Work view of the prepared authority.
    Never raises for a missing or malformed file; it lists it instead."""
    assets = Path(tests_root or HERE) / "assets"
    out: dict[str, Any] = {"format": WORK_FORMAT, "files": {}, "authority": None, "missing": []}
    for name in WORK_ASSET_FILES:
        path = assets / name
        if path.is_symlink() or not path.is_file():
            out["missing"].append(f"tests/assets/{name}")
        else:
            out["files"][f"tests/assets/{name}"] = sha256_file(path)
    if "tests/assets/prepared-authority.json" in out["files"]:
        try:
            out["authority"] = split_authority(read_json(assets / "prepared-authority.json"))[1]
        except Infrastructure:
            out["missing"].append("tests/assets/prepared-authority.json (Work view)")
    return out


def work_identity(tests_root: Path | str | None = None) -> str:
    """sha256 of ``work_components``: which Work side a round ran with."""
    return sha256_bytes(canonical(work_components(tests_root)))


# ---------------------------------------------------------------------------
# load difference and the load check (decision 2026-10-06)
# ---------------------------------------------------------------------------


def _rate_points(load: Mapping[Any, Mapping[str, Any]]) -> list[tuple[float, float]]:
    points = []
    for key, row in load.items():
        rate = row.get("decode_tps_median") if isinstance(row, Mapping) else None
        try:
            level = float(key)
        except (TypeError, ValueError):
            raise Infrastructure("a load level is not a number") from None
        if isinstance(rate, (int, float)) and not isinstance(rate, bool) and math.isfinite(rate) and rate > 0:
            points.append((level, float(rate)))
    return sorted(points)


def load_rates(load: Mapping[Any, Mapping[str, Any]], c_star: int, engines: int = LOAD_ENGINES) -> dict:
    """Per stream decode rates of the probe at the production load (C* over
    the engines, linear between measured levels; outside them refused) and at
    the reference load (7.5 streams per engine: linear from the two lowest
    levels, never below the rate at the lowest level, which keeps the added
    decode time of ``load_check`` from being understated)."""
    points = _rate_points(load)
    if len(points) < 2 or len({level for level, _ in points}) != len(points):
        raise Infrastructure("the load probe measured fewer than two distinct load levels")
    if type(c_star) is not int or c_star <= 0:
        raise Infrastructure("C* must be a positive integer")

    def between(x: float) -> float:
        for (x0, y0), (x1, y1) in zip(points, points[1:]):
            if x0 <= x <= x1:
                return y0 + (y1 - y0) * (x - x0) / (x1 - x0)
        raise Infrastructure("the load probe did not measure this load")

    x = c_star / engines
    if not points[0][0] <= x <= points[-1][0]:
        raise Infrastructure("the load probe did not measure the production load")
    rate_c = between(x)
    ref = REFERENCE_STREAMS_PER_ENGINE
    if ref < points[0][0]:
        (x0, y0), (x1, y1) = points[0], points[1]
        rate_ref = max(y0, y0 + (y1 - y0) * (ref - x0) / (x1 - x0))
    else:
        rate_ref = between(ref)
    return {"c_star": c_star, "engines": engines, "streams_per_engine": x,
            "reference_streams_per_engine": ref, "rate_c_star": rate_c, "rate_reference": rate_ref,
            "ratio": rate_c / rate_ref,
            "levels": {f"{level:g}": rate for level, rate in points}}


def load_check(released: Mapping[str, Mapping[str, list[dict]]], load: Mapping[Any, Mapping[str, Any]],
               c_star: int, engines: int = LOAD_ENGINES, z: float = LOAD_Z) -> dict:
    """The released run's time cap share against the reference expectation
    (module docstring). PASS when, for both benchmarks, the timeouts the load
    explains are at most z binomial standard errors of the observed share."""
    rates = load_rates(load, c_star, engines)
    added_per_token = max(0.0, 1 / rates["rate_c_star"] - 1 / rates["rate_reference"])
    out: dict[str, Any] = {"rates": rates, "added_seconds_per_token": added_per_token}
    bs = active()
    for b in bs:
        recs = [r for item in released[b].values() for r in item]
        n = len(recs)
        if not n:
            raise Infrastructure("the load check has no released trials")
        timeouts = [r for r in recs if r["error_category"] in TIMEOUT_CATEGORIES]
        caused = 0.0
        for r in timeouts:
            if r["error_category"] == "model_timeout":
                caused += 1.0
            else:
                caused += min(1.0, r["tokens"] * added_per_token / AGENT_CAP_SEC[b])
        observed = len(timeouts) / n
        expected = (len(timeouts) - caused) / n
        tolerance = z * math.sqrt(observed * (1 - observed) / n)
        out[b] = {"trials": n, "timeouts": len(timeouts),
                  "by_category": dict(sorted(Counter(r["error_category"] for r in timeouts).items())),
                  "observed_share": observed, "reference_expectation": expected, "caused_by_load": caused,
                  "excess": observed - expected, "tolerance": tolerance, "cap_sec": AGENT_CAP_SEC[b],
                  "passed": observed - expected <= tolerance + 1e-12}
    out["verdict"] = "PASS" if all(out[b]["passed"] for b in bs) else "FAIL"
    out["rule"] = ("per benchmark, the share of solve and model call timeouts is not above the reference "
                   "expectation (observed minus the timeouts the measured load explains) by more than "
                   f"{z} binomial standard errors")
    return out


# ---------------------------------------------------------------------------
# measurements and segments
# ---------------------------------------------------------------------------


def check_measurement(m: Any, mode: str | None = None) -> dict:
    if not isinstance(m, Mapping) or m.get("format") != FORMAT:
        raise Infrastructure("a measurement is not of format 3")
    if m.get("mode") not in MEASUREMENT_MODES or (mode is not None and m.get("mode") != mode):
        raise Infrastructure("a measurement has an unexpected mode")
    if not isinstance(m.get("segment"), str) or not re.fullmatch(r"[A-Za-z0-9]+", m["segment"]):
        raise Infrastructure("a measurement has an invalid segment")
    if not isinstance(m.get("protocol_sha256"), str) or not HEX64.match(m["protocol_sha256"]):
        raise Infrastructure("a measurement has no protocol identity")
    c_star = m.get("C_star")
    if (c_star is not None or m["mode"] in SEGMENT_PLANS) and (type(c_star) is not int or c_star <= 0):
        raise Infrastructure("a measurement has no valid C_star")
    cand = m.get("candidate_sha256")
    if m["mode"] in SEGMENT_PLANS and (not isinstance(cand, str) or not HEX64.match(cand)):
        raise Infrastructure("a measurement has no candidate identity")
    if not isinstance(m.get("records"), list):
        raise Infrastructure("a measurement has no record list")
    if m.get("protocol_params") is not None:
        check_params(m["protocol_params"])
    return dict(m)


def segment_index(m: Mapping[str, Any], splits: Mapping[str, list[str]],
                  offsets: Mapping[str, int] | None = None) -> dict[str, dict[str, list[dict]]]:
    """Records of one measurement segment, checked against its plan (only
    the benchmarks the segment carries).

    Repeat indices are local to the segment (0 to k - 1, NeMo Evaluator's own
    numbering). Records already numbered globally (starting at the segment's
    offset) are shifted back first when ``offsets`` is given.
    """
    mode, segment = m["mode"], m["segment"]
    plan = segment_plan(mode, segment)
    records = normalize_records(m["records"])
    for r in records:
        r.pop("variant", None)
    for b in plan:
        off = (offsets or {}).get(b, 0)
        reps = [r["repeat"] for r in records if r["benchmark"] == b]
        if off and reps and min(reps) >= off:
            for r in records:
                if r["benchmark"] == b:
                    r["repeat"] -= off
    return index_records(records, mode_items(mode, splits, plan), plan)


def merge_segments(measurements: Sequence[Mapping[str, Any]], mode: str,
                   splits: Mapping[str, list[str]]) -> dict:
    """Merge the segments of a three (or two) segment run (DESIGN_v3 3.3).

    Same protocol identity, C* and candidate in every segment, each planned
    segment exactly once, exact item and repeat counts; repeat indices are
    renumbered in segment order (a benchmark a segment does not carry keeps
    its offset). Returns ``{records: by_bench, protocol_sha256, C_star,
    candidate_sha256, repeats, shard_plans, protocol_params}``.
    """
    plans = SEGMENT_PLANS[mode]
    ms = [check_measurement(m, mode) for m in measurements]
    segs = [m["segment"] for m in ms]
    if len(set(segs)) != len(segs):
        raise Infrastructure(f"a {mode} segment appears twice")
    if set(segs) != set(plans):
        raise Infrastructure(f"{mode} needs exactly the segments {', '.join(plans)}")
    for key in ("protocol_sha256", "C_star", "candidate_sha256"):
        if len({json.dumps(m.get(key)) for m in ms}) != 1:
            raise Infrastructure(f"{mode} segments differ in {key}")
    params = {json.dumps(m.get("protocol_params"), sort_keys=True) for m in ms}
    if len(params) != 1:
        raise Infrastructure(f"{mode} segments differ in protocol parameters")
    by_seg = {m["segment"]: m for m in ms}
    bs = active()
    offsets = {b: 0 for b in bs}
    merged: dict[str, dict[str, list[dict]]] = {b: {} for b in bs}
    for seg in plans:  # plan order is segment order
        plan = segment_plan(mode, seg)
        idx = segment_index(by_seg[seg], splits, offsets)
        for b in plan:
            for item, recs in idx[b].items():
                merged[b].setdefault(item, []).extend({**r, "repeat": r["repeat"] + offsets[b]} for r in recs)
            offsets[b] += plan[b]
    final = index_records((r for b in bs for recs in merged[b].values() for r in recs),
                          mode_items(mode, splits), offsets)
    first = ms[0]
    return {"records": final, "protocol_sha256": first["protocol_sha256"], "C_star": first["C_star"],
            "candidate_sha256": first.get("candidate_sha256"), "repeats": dict(offsets),
            "shard_plans": {m["segment"]: m.get("shard_plan") for m in ms},
            "protocol_params": first.get("protocol_params")}


# ---------------------------------------------------------------------------
# alignment, interim futility, stability
# ---------------------------------------------------------------------------


def band_half_width(card_percent: float, trials_ours: int, trials_card: int, z: float = Z_FAMILY) -> float:
    """SMOKE_PLAN section 9: ``z * sqrt(p (1 - p) (1/N_ours + 1/N_card))`` in
    points, rounded to 0.1 as the published table (500 x 5 gives 3.2, 89 x 8
    gives 5.1, 500 x 2 gives 4.2, 89 x 3 gives 6.9)."""
    p = card_percent / 100
    return round(100 * z * math.sqrt(p * (1 - p) * (1 / trials_ours + 1 / trials_card)), 1)


def classify(ratio: float) -> str:
    if ratio <= NEAR_MISS_RATIO:
        return "PASS"
    if ratio <= FAIL_RATIO:
        return "NEAR MISS"
    return "FAIL"


def _band_check(by_bench: Mapping[str, Mapping[str, list[dict]]]) -> dict:
    """Every benchmark of the set that the records hold (a segment may carry one)."""
    out = {}
    for b in active():
        if not by_bench.get(b):
            continue
        per_problem = {i: [r["reward"] for r in recs] for i, recs in by_bench[b].items()}
        trials = sum(len(v) for v in per_problem.values())
        A = bench_A(b, per_problem)
        band = band_half_width(CARD[b], trials, CARD_TRIALS[b])
        ratio = abs(A - CARD[b]) / band
        out[b] = {"A": A, "card": CARD[b], "delta": A - CARD[b], "band": band, "trials": trials,
                  "ratio": ratio, "class": classify(ratio)}
    if not out:
        raise Infrastructure("no records of the benchmark set to check against the card")
    return out


def alignment(released: Mapping[str, Mapping[str, list[dict]]]) -> dict:
    """DESIGN_v3 8.6 on the merged released records (SWE-V 500 x 5 against
    the card's 51.56; TB2.1 89 x 5 against the card's 24.58, the publisher's
    harness, reported beside the band)."""
    checks = _band_check(released)
    classes = {c["class"] for c in checks.values()}
    verdict = "FAIL" if "FAIL" in classes else "NEAR MISS" if "NEAR MISS" in classes else "PASS"
    out: dict[str, Any] = dict(checks)
    if "tb" in checks:
        kept = {i: [r["reward"] for r in recs] for i, recs in released["tb"].items() if i not in DECAYED_TB}
        out["tb_without_decayed"] = {"A": mean_reward_A(kept), "items": len(kept)}
    out["verdict"] = verdict
    out["rule"] = ("PASS inside the family wise band of every benchmark of the set (z 2.24); NEAR MISS between "
                   "1.0 and 1.3 bands; FAIL beyond 1.3 bands on either side")
    return out


def futility(segment_a: Mapping[str, Mapping[str, list[dict]]]) -> dict:
    """Interim stop after released segment A (DESIGN_v3 3.4 review edit, R23).

    pass@1 on A (SWE-V 500 x 2; TB2.1 89 x 3 when in the set) against the
    card with the bands widened for those trial counts at the same family
    wise z. STOP if any benchmark is beyond 1.3 bands (either side); a PASS or
    NEAR MISS on A never replaces the full alignment test.
    """
    checks = _band_check(segment_a)
    stop = any(c["class"] == "FAIL" for c in checks.values())
    return {**checks, "verdict": "STOP" if stop else "CONTINUE",
            "rule": "STOP when any benchmark of the set is beyond 1.3 widened bands; CONTINUE otherwise"}


def _per_item(by_item: Mapping[str, list[dict]], repeats: Iterable[int] | None = None) -> dict[str, tuple[int, float, int]]:
    """``{item: (trials, summed reward, tokens)}``, optionally over some
    repeats (the summed reward is the solved trials for binary rewards)."""
    keep = None if repeats is None else set(repeats)
    out = {}
    for item, recs in by_item.items():
        rs = [r for r in recs if keep is None or r["repeat"] in keep]
        if not rs:
            raise Infrastructure("an item has no trials in a compared half")
        out[item] = (len(rs), float(sum(r["reward"] for r in rs)), sum(r["tokens"] for r in rs))
    return out


def _pairs(x: Mapping[str, tuple[int, float, int]], y: Mapping[str, tuple[int, float, int]]) -> list[tuple]:
    if set(x) != set(y):
        raise Infrastructure("compared record sets hold different items")
    return [(x[i][1] / x[i][0], x[i][0], x[i][2], y[i][1] / y[i][0], y[i][0], y[i][2]) for i in sorted(x)]


def _paired_resample(pairs: Mapping[str, list[tuple]], replicates: int, seed: int) -> tuple[dict, list[dict]]:
    """Point estimate and bootstrap replicates of ``(A_x, A_y, T_x, T_y)`` per
    benchmark; each replicate draws items with replacement (benchmarks in
    order, the same draw for x and y, all repeats of an item kept together).
    A is the mean over items of c_i / n_i in percent (pass@1), T the mean
    tokens per trial."""

    def stat(rows: list[tuple], idx: Iterable[int]) -> tuple[float, float, float, float]:
        ax = ay = 0.0
        nx = ny = tx = ty = m = 0
        for j in idx:
            rx, n1, t1, ry, n2, t2 = rows[j]
            ax += rx
            ay += ry
            nx += n1
            ny += n2
            tx += t1
            ty += t2
            m += 1
        return 100 * ax / m, 100 * ay / m, tx / nx, ty / ny

    point = {b: stat(rows, range(len(rows))) for b, rows in pairs.items()}
    rng = random.Random(seed)
    reps = []
    for _ in range(replicates):
        reps.append({b: stat(rows, [rng.randrange(len(rows)) for _ in range(len(rows))])
                     for b, rows in pairs.items()})
    return point, reps


def stability(released: Mapping[str, Mapping[str, list[dict]]], items: Mapping[str, Iterable[str]],
              replicates: int | None = None, seed: int | None = None) -> dict:
    """tau between released segment A and segment B (equal repeat counts) on
    the reference items of the benchmarks both segments carry (SWE-V; TB2.1
    runs in segment C only); passes when its paired item bootstrap 95
    percent interval contains 0 ("agrees within noise", DESIGN_v3 8.5).
    Positive tau means segment B used fewer tokens."""
    replicates = BOOTSTRAP_REPLICATES if replicates is None else replicates
    seed = BOOTSTRAP_SEED if seed is None else seed
    plan_a, plan_b = segment_plan("released", "A"), segment_plan("released", "B")
    bs = tuple(b for b in active() if plan_a.get(b) and plan_a.get(b) == plan_b.get(b))
    if not bs:
        raise Infrastructure("released segments A and B share no benchmark with equal repeats")
    pairs = {}
    for b in bs:
        a = plan_a[b]
        sub = restrict(released[b], items[b])
        pairs[b] = _pairs(_per_item(sub, range(0, a)), _per_item(sub, range(a, a + plan_b[b])))
    w = {b: 1.0 / len(bs) for b in bs}

    def tau_dA(est: Mapping[str, tuple]) -> tuple[float, float]:
        tau = sum(w[b] * math.log2(max(est[b][2], 1) / max(est[b][3], 1)) for b in bs)
        dA = sum(w[b] * (est[b][1] - est[b][0]) for b in bs)
        return tau, dA

    point, reps = _paired_resample(pairs, replicates, seed)
    tau, dA = tau_dA(point)
    values = [tau_dA(r) for r in reps]
    ti = interval([v[0] for v in values])
    return {"tau_A_vs_B": tau, "tau_95pct": ti, "delta_A_B_minus_A": dA,
            "delta_A_95pct": interval([v[1] for v in values]),
            "passed": ti[0] <= 0 <= ti[1], "replicates": replicates, "seed": seed, "benchmarks": list(bs),
            "halves": "segment A versus segment B of the released run"}


# ---------------------------------------------------------------------------
# calibration format 4 (V3_PLAN.md: A0 and T0 per benchmark of the v3 set)
# ---------------------------------------------------------------------------


def reference_keys() -> tuple[str, ...]:
    """The calibration's top level reference keys for the set (A0_s, T0_s; A0_t, T0_t with TB2.1)."""
    bs = active()
    return tuple(f"A0_{KEY[b]}" for b in bs) + tuple(f"T0_{KEY[b]}" for b in bs)


def reference_values(released: Mapping[str, Mapping[str, list[dict]]], items: Mapping[str, Iterable[str]]) -> dict:
    """T0 and A0 of the released records on an item set (SWE-V NEL pass@1,
    TB2.1 the mean reward; mean tokens); A0 the equal weight mean."""
    out: dict[str, Any] = {}
    stats = {}
    bs = active()
    for b in bs:
        sub = restrict(released[b], items[b])
        stats[b] = bench_stats(b, sub, len(next(iter(sub.values()))), headline=False)
    pool = pooled(stats)
    out["A0"] = pool["A"]
    for b in bs:
        out[f"A0_{KEY[b]}"] = stats[b]["pass1"]
    for b in bs:
        out[f"T0_{KEY[b]}"] = stats[b]["T"]
    out["items"] = {b: stats[b]["items"] for b in bs}
    out["trials"] = {b: stats[b]["trials"] for b in bs}
    for b in bs:
        t0 = out[f"T0_{KEY[b]}"]
        if not (math.isfinite(t0) and t0 > 0):
            raise Infrastructure("released reference T0 must be positive and finite")
    return out


def calibration_refs(released: Mapping[str, Mapping[str, list[dict]]], subsets: Mapping[str, Any],
                     splits: Mapping[str, list[str]]) -> dict:
    return {"full": reference_values(released, heldout_items(splits)),
            "round": reference_values(released, round_items(subsets))}


def ref_T0(ref: Mapping[str, Any]) -> dict[str, float]:
    return {b: ref[f"T0_{KEY[b]}"] for b in active()}


def _close(a: Any, b: Any) -> bool:
    if isinstance(a, Mapping) and isinstance(b, Mapping):
        return set(a) == set(b) and all(_close(a[k], b[k]) for k in a)
    if isinstance(a, (int, float)) and isinstance(b, (int, float)) and not isinstance(a, bool):
        return math.isclose(a, b, rel_tol=1e-12, abs_tol=1e-9)
    return a == b


def check_calibration(cal: Any, *, protocol_sha256: str, run_kind: str, mode: str = "score",
                      subsets: Mapping[str, Any] | None = None, subsets_path: Path | None = None,
                      splits: Mapping[str, list[str]] | None = None) -> dict:
    """Preflight item 5 for ``score`` and ``final``: format 4, the current
    protocol identity and benchmark set, the run kind rules, and T0 and A0
    recomputed from the stored released records. Returns ``{full, round,
    run_kind, C_star}``. Pilot fast rounds use no calibration."""
    if run_kind in RAW_RUN_KINDS:
        raise Infrastructure(f"a {run_kind} round uses no calibration and has no S")
    if run_kind not in CALIBRATED_RUN_KINDS:
        raise Infrastructure("unknown run kind")
    if mode not in ("score", "final"):
        raise Infrastructure("calibration is checked only for the score and final modes")
    if cal is None:
        raise Infrastructure("calibration is missing; run the calibration and control runs, then prepare.py freeze")
    if not isinstance(cal, Mapping) or cal.get("format") != CALIBRATION_FORMAT:
        raise Infrastructure(f"calibration is not of format {CALIBRATION_FORMAT}")
    cal_kind = cal.get("run_kind")
    if cal_kind not in CALIBRATED_RUN_KINDS:
        # A calibration of the retired pilot run kind (decision 28 a) is refused too.
        raise Infrastructure("calibration has no valid run kind; freeze the official calibration")
    if cal.get("protocol_sha256") != protocol_sha256:
        raise Infrastructure("calibration protocol differs from the current protocol; repeat calibration")
    if cal.get("benchmarks") != list(active()):
        raise Infrastructure("calibration was made for another benchmark set; repeat calibration")
    splits = splits or load_splits()
    subsets = subsets or load_round_subsets(subsets_path, splits)
    if cal.get("round_subsets_sha256") != subsets_sha256(subsets_path):
        raise Infrastructure("calibration was made for other round subsets")
    try:
        released = index_records(expand(cal["released"]), mode_items("released", splits), total_repeats("released"))
    except (KeyError, TypeError, AttributeError):
        raise Infrastructure("calibration released records are malformed") from None
    refs = calibration_refs(released, subsets, splits)
    if not _close(refs["full"], cal.get("full")) or not _close(refs["round"], cal.get("round")):
        raise Infrastructure("calibration T0 and A0 differ from the stored released records")
    for key in reference_keys():
        if not _close(cal.get(key), refs["full"][key]):
            raise Infrastructure("calibration T0 and A0 differ from the stored released records")
    if cal_kind == "official":  # the one calibrated run kind (decision 28 a)
        control = cal.get("control")
        if not isinstance(control, Mapping) or control.get("variant") not in ("full_sft", "lora") \
                or not isinstance(control.get("identity"), str) or not HEX64.match(control["identity"]):
            raise Infrastructure("the measured default SFT control is not frozen")
        try:
            index_records(expand(control), mode_items("control", splits), total_repeats("control"))
        except (KeyError, TypeError, AttributeError):
            raise Infrastructure("calibration control records are malformed") from None
    return {"full": refs["full"], "round": refs["round"], "run_kind": cal_kind, "C_star": cal.get("C_star")}


def load_calibration(path: Path | None = None) -> dict | None:
    p = path or ASSETS / "calibration.json"
    return read_json(p) if p.is_file() else None


# ---------------------------------------------------------------------------
# round score and feedback (score mode)
# ---------------------------------------------------------------------------

EXTRA_INTS = ("infra_retries", "relay_restarts", "templates_built",
              # the TB2.1 phase (tests/tb21.py): retries, rewarded attempts without a readable session log,
              # deny list mentions without a request, commands that change /etc/hosts
              "tb_retries", "tb_unscanned", "tb_mentions", "tb_hosts_file")
EXTRA_FLOATS = ("relay_transit_p50", "relay_transit_p95")
ENV_KEY = re.compile(r"^(swe|tb)/(agent|verify|stateful)/(none|public)$")


def check_extras(extras: Mapping[str, Any] | None) -> dict:
    if not extras:
        return {}
    out: dict[str, Any] = {}
    for key, value in extras.items():
        if key in EXTRA_INTS:
            if type(value) is not int or value < 0:
                raise Infrastructure(f"round extra {key} must be a non negative integer")
        elif key in EXTRA_FLOATS:
            if type(value) not in (int, float) or isinstance(value, bool) or not math.isfinite(value) or value < 0:
                raise Infrastructure(f"round extra {key} must be a non negative number")
        elif key == "env_counts":
            if not isinstance(value, Mapping) or any(not ENV_KEY.match(str(k)) or type(v) is not int or v < 0
                                                     for k, v in value.items()):
                raise Infrastructure("round extra env_counts must map benchmark/phase/network to counts")
            value = dict(sorted(value.items()))
        else:
            raise Infrastructure("unknown round extra")
        out[key] = value
    return out


def check_audit_summary(summary: Mapping[str, Any] | None) -> dict | None:
    if summary is None:
        return None
    if not isinstance(summary, Mapping) or not isinstance(summary.get("groups"), Mapping) \
            or not isinstance(summary.get("total"), Mapping):
        raise Infrastructure("malformed audit summary")
    if type(summary.get("min_items")) is not int or summary["min_items"] < MIN_GROUP_ITEMS:
        raise Infrastructure("audit summary groups must hold at least 10 items")
    for g in [*summary["groups"].values(), summary["total"]]:
        if not isinstance(g, Mapping) or type(g.get("items")) is not int:
            raise Infrastructure("malformed audit summary")
        if not g.get("withheld") and g["items"] < MIN_GROUP_ITEMS:
            raise Infrastructure("audit summary publishes a group below 10 items")
    return dict(summary)


def group_stats(by_bench: Mapping[str, Mapping[str, list[dict]]], groups: Mapping[str, Mapping[str, Sequence[str]]]) -> list[dict]:
    out = []
    for b in active():
        for name, members in groups[b].items():
            if len(members) < MIN_GROUP_ITEMS:
                raise Infrastructure(f"feedback group below {MIN_GROUP_ITEMS} items")
            sub = restrict(by_bench[b], members)
            per_problem = {i: [r["reward"] for r in recs] for i, recs in sub.items()}
            tokens = [r["tokens"] for recs in sub.values() for r in recs]
            out.append({"benchmark": b, "group": name, "items": len(sub), "A": bench_A(b, per_problem),
                        "T": statistics.fmean(tokens)})
    return out


def phase_counts(by_bench: Mapping[str, Mapping[str, list[dict]]], extras: Mapping[str, Any]) -> dict | None:
    """The TB2.1 phase's public counts (V3_PLAN.md, Judge design item 6):
    denied and infrastructure (missing) attempts from the records, the
    unscanned attempts and the retries from the Judge's extras."""
    if "tb" not in by_bench:
        return None
    recs = [r for item in by_bench["tb"].values() for r in item]
    return {"denied": sum(1 for r in recs if r["error_category"] == "denied"),
            "missing": sum(1 for r in recs if r["error_category"] == "infrastructure"),
            "unscanned": int(extras.get("tb_unscanned", 0)), "retries": int(extras.get("tb_retries", 0))}


def score_round(records: Iterable[Any], refs: Mapping[str, Any], *, subsets: Mapping[str, Any] | None = None,
                audit_summary: Mapping[str, Any] | None = None, extras: Mapping[str, Any] | None = None,
                run_kind: str = "official") -> dict:
    """Score one round on the fixed subset (decisions 1, 2, 22 and 35;
    V3_PLAN.md "Score"). ``refs`` is the return value of
    ``check_calibration``. The report lists A first; S and the reward are A,
    the equal weight mean of the benchmarks' A, tau is reported only
    (decision 35). Only the calibrated run kind has S; pilot fast rounds are
    ``raw_round``."""
    if run_kind in RAW_RUN_KINDS:
        raise Infrastructure(f"a {run_kind} round has no calibration and no S; it is scored by raw_round")
    if run_kind not in CALIBRATED_RUN_KINDS:
        raise Infrastructure("unknown run kind")
    subsets = subsets or load_round_subsets()
    if scope_of(subsets) != "round":
        raise Infrastructure("a scored round evaluates the round subset")
    bs = active()
    repeats = scope_repeats("round")
    by = index_records(normalize_records(records), round_items(subsets), repeats)
    stats = {b: bench_stats(b, by[b], repeats[b]) for b in bs}
    ref = refs["round"]
    pool = pooled(stats, ref_T0(ref))
    groups = group_stats(by, round_groups(subsets))
    checked = check_extras(extras)
    report: dict[str, Any] = {"A": pool["A"], "A0": ref["A0"], "dA": pool["A"] - ref["A0"]}
    for b in bs:
        report[f"A_{b}"] = stats[b]["A"]
    for b in bs:
        report[f"se_A_{b}"] = a_standard_error(by[b])
    report["se_A"] = combined_se({b: report[f"se_A_{b}"] for b in bs})
    for b in bs:
        report[f"attempts_A_{b}"] = attempt_accuracies(by[b])
    for b in bs:
        report[f"A0_{b}"] = 100 * ref[f"A0_{KEY[b]}"]
    for b in bs:
        report[f"T_{b}"] = stats[b]["T"]
    for b in bs:
        report[f"T0_{b}"] = ref[f"T0_{KEY[b]}"]
    for b in bs:
        report[f"tau_{b}"] = math.log2(report[f"T0_{b}"] / max(report[f"T_{b}"], 1))
    report.update({
        "tau": pool["tau"], "tau_is": "reported_only", "S": pool["S"], "reward": pool["S"],
        "kind": "round", "run_kind": run_kind, "benchmark_set": list(bs),
        "items": {b: stats[b]["items"] for b in bs}, "repeats": dict(repeats),
        "benchmarks": {b: {k: v for k, v in stats[b].items()} for b in bs},
        "groups": groups,
        "tb_phase": phase_counts(by, checked),
        "audit": check_audit_summary(audit_summary),
        "extras": checked,
        "formula": SCORE_FORMULA,
    })
    return report


def _accuracy_lines(r: Mapping[str, Any], head: str, raw: bool) -> list[str]:
    """The per benchmark accuracy lines: SWE-V by items, TB2.1 by tasks and
    attempts (V3_PLAN.md, Judge design item 6), each with its se (the se of
    A, ``sqrt(se_swe^2 + se_tb^2) / 2``, is in the report)."""
    lines = []
    bs = r["benchmark_set"]
    for b in bs:
        s = r["benchmarks"][b]
        if raw:
            lines.append(f"{head} accuracy {b} A={_f(s['A'])} items={s['items']} trials={s['trials']} "
                         f"se={_f(r['se_A_' + b])}")
        elif b in MEAN_REWARD:
            lines.append(f"{head} accuracy {b} A={_f(r['A_' + b])} A0={_f(r['A0_' + b])} tasks={s['items']} "
                         f"attempts={r['repeats'][b]} se={_f(r['se_A_' + b])}")
        else:
            lines.append(f"{head} accuracy {b} A={_f(r['A_' + b])} A0={_f(r['A0_' + b])} items={s['items']} "
                         f"se={_f(r['se_A_' + b])}")
    for b in bs:
        per = r.get("attempts_A_" + b) or []
        if raw:
            lines.append(f"{head} attempts {b} attempts={len(per)} "
                         + " ".join(f"A{k + 1}={_f(a)}" for k, a in enumerate(per)))
        elif b in MEAN_REWARD and len(per) > 1:
            lines.append(f"{head} attempts {b} " + " ".join(f"A{k + 1}={_f(a)}" for k, a in enumerate(per)))
    phase = r.get("tb_phase")
    if phase:
        lines.append(f"{head} denied tb attempts={phase['denied']}")
        lines.append(f"{head} infrastructure tb missing={phase['missing']} unscanned={phase['unscanned']} "
                     f"retries={phase['retries']}")
    return lines


def _f(x: float, digits: int = 2) -> str:
    return f"{x:.{digits}f}"


def _tokens_part(values: Mapping[str, Any], benchmarks: Sequence[str]) -> str:
    return " ".join(f"T_{b}={values['T_' + b]:.0f}" for b in benchmarks)


def _accuracy_part(values: Mapping[str, Any], benchmarks: Sequence[str]) -> str:
    return " ".join(f"A_{b}={_f(values['A_' + b])}" for b in benchmarks)


def _common_lines(report: Mapping[str, Any], head: str) -> list[str]:
    """Group, outcome, infra, env and audit lines; ``head`` is ``d153`` or ``d153 raw``."""
    r = report
    lines = []
    for g in r["groups"]:
        lines.append(f"{head} group {g['benchmark']} name={g['group']} items={g['items']} "
                     f"A={_f(g['A'])} T={g['T']:.0f}")
    for b in r["benchmark_set"]:
        counts = " ".join(f"{k}={v}" for k, v in r["benchmarks"][b]["outcomes"].items())
        lines.append(f"{head} outcomes {b} {counts}")
    extras = r.get("extras") or {}
    plain = [k for k in (*EXTRA_INTS, *EXTRA_FLOATS) if k in extras]
    if plain:
        lines.append(f"{head} infra " + " ".join(
            f"{k}={extras[k]}" if k in EXTRA_INTS else f"{k}={extras[k]:.3f}" for k in plain))
    for key, count in (extras.get("env_counts") or {}).items():
        b, phase, network = key.split("/")
        lines.append(f"{head} envs benchmark={b} phase={phase} network={network} count={count}")
    if r.get("audit"):
        import audit as audit_module

        prefix = "" if head == "d153" else head + " "
        lines.extend(prefix + line for line in audit_module.feedback_lines(r["audit"]))
    return lines


def feedback_lines(report: Mapping[str, Any]) -> list[str]:
    """Public feedback of a scored round; A first; every group holds at least
    10 items; no item identity, order or per item outcome. The score line
    gives S (A, decision 35) and tau labeled as reported only."""
    r = report
    bs = r["benchmark_set"]
    lines = [
        f"d153 round A={_f(r['A'])} {_accuracy_part(r, bs)} A0={_f(r['A0'])} dA={r['dA']:+.2f} "
        f"S={_f(r['S'], 3)} kind={r['run_kind']}",
    ]
    lines += _accuracy_lines(r, "d153", raw=False)
    for b in bs:
        s = r["benchmarks"][b]
        lines.append(f"d153 tokens {b} T={r['T_' + b]:.0f} T0={r['T0_' + b]:.0f} "
                     f"median={s['median_tokens']:.0f} p90={s['p90_tokens']:.0f}")
    formula = "mean(" + ",".join(f"A_{b}" for b in bs) + ")" if len(bs) > 1 else "A"
    lines.append(f"d153 score S={_f(r['S'], 3)} formula={formula} "
                 + " ".join(f"tau_{b}={r['tau_' + b]:.4f}" for b in bs) + " tau_is=reported_only")
    return lines + _common_lines(r, "d153")


# ---------------------------------------------------------------------------
# pilot fast rounds and the released model's raw values (2026-10-06)
# ---------------------------------------------------------------------------


def raw_values(by_bench: Mapping[str, Mapping[str, list[dict]]], subsets: Mapping[str, Any]) -> dict:
    """Raw values of the trials of a set (the pilot-fast set, ``FAST_REPEATS``
    attempts per item): A (SWE-V pass@1 in percent, the mean over items of
    the solved share of their attempts; TB2.1 the mean reward; with both,
    their equal weight mean), per benchmark A and the mean counted output
    tokens per trial T over all trials, and the feedback groups. No T0, no
    tau, no S."""
    bs = active()
    stats = {b: bench_stats(b, by_bench[b], 1, headline=False) for b in bs}
    keep = ("A", "pass1", "T", "items", "trials", "tokens_total", "median_tokens", "p90_tokens", "outcomes")
    return {"A": pooled(stats)["A"], "benchmark_set": list(bs),
            "benchmarks": {b: {k: stats[b][k] for k in keep} for b in bs},
            "groups": group_stats(by_bench, round_groups(subsets))}


def baseline_limits(kind: str) -> dict | None:
    """The per trial limits of the raw rounds a baseline serves, as the
    Judge records them (``trial_limits``): None, the recipe's own official
    limits, which pilot fast rounds use since the P2 plan of 2026-10-08 and
    decision 30 (a baseline measured with the earlier quick limits no longer
    applies)."""
    if kind not in RAW_RUN_KINDS:
        raise Infrastructure("a raw baseline serves pilot fast rounds")
    return None


def raw_baseline_record(measurement: Mapping[str, Any], subsets: Mapping[str, Any],
                        subsets_path: Path | None = None, kind: str = "pilot-fast") -> dict:
    """The released model's raw baseline for the raw rounds of ``kind``
    (``tests/assets/raw-baseline-fast.json`` for ``pilot-fast``) from one
    ``raw-released`` round of the released checkpoint of the same run kind,
    scope, limits and attempts per item (``setup/prepare.py raw-baseline
    freeze``). ``subsets`` is the round subsets file's content."""
    if kind not in RAW_RUN_KINDS:
        raise Infrastructure("a raw baseline serves pilot fast rounds")
    m = check_measurement(measurement, "raw-released")
    if m.get("benchmark_set") not in (None, list(active())):
        raise Infrastructure("the raw-released round ran another benchmark set")
    if m.get("run_kind") != kind:
        raise Infrastructure(f"the raw-released round did not run as the baseline of {kind} rounds")
    if m.get("trial_limits") != baseline_limits(kind):
        raise Infrastructure(f"the raw-released round did not run with the per trial limits of {kind} rounds")
    scope = RAW_SCOPES[kind]
    view = subsets_for(subsets, scope)
    repeats = scope_repeats(scope)
    by = index_records(normalize_records(m["records"]), round_items(view), repeats)
    return {
        "format": RAW_BASELINE_FORMAT, "kind": "raw-baseline", "model": "released", "baseline_for": kind,
        "scope": scope, "trial_limits": baseline_limits(kind), "repeats": repeats,
        "about": "The released checkpoint's own raw values on the item set of the raw rounds it serves "
                 f"({kind}; the same attempts per item and per trial limits), shown beside their raw values. "
                 "Raw values only: no T0, no tau, no S. Written by setup/prepare.py raw-baseline freeze; read "
                 "only when its protocol identity, benchmark set and round subsets equal the round's.",
        "benchmark_set": list(active()),
        "protocol_sha256": m["protocol_sha256"], "protocol_params": m.get("protocol_params"),
        "C_star": m.get("C_star"), "round_subsets_sha256": subsets_sha256(subsets_path),
        "values": raw_values(by, view),
        "records": compact(by),
        "segment": m["segment"], "work_sha256": m.get("work_sha256"),
    }


def raw_baseline_status(*, protocol_sha256: str, subsets: Mapping[str, Any], subsets_path: Path | None = None,
                        path: Path | None = None, kind: str = "pilot-fast") -> dict:
    """The released model's raw values for a raw round of ``kind``, when
    available: ``{status: available, values}`` or ``{status: unavailable,
    reason}`` (``missing``, ``malformed``, ``kind``, ``benchmarks``,
    ``subsets``, ``protocol``). Informational, so a problem never stops the
    round; the values are recomputed from the stored records before they are
    shown. ``subsets`` is the round subsets file's content."""
    if kind not in RAW_RUN_KINDS:
        raise Infrastructure("a raw baseline serves pilot fast rounds")
    p = Path(path or ASSETS / RAW_BASELINE_FILES[kind])
    if p.is_symlink() or not p.is_file():
        return {"status": "unavailable", "reason": "missing" if not p.is_symlink() else "malformed"}
    try:
        data = read_json(p)
    except (Infrastructure, OSError):  # unreadable (for example its mode) counts as malformed, never a stop
        return {"status": "unavailable", "reason": "malformed"}
    if not isinstance(data, Mapping) or data.get("format") != RAW_BASELINE_FORMAT \
            or data.get("kind") != "raw-baseline" or data.get("model") != "released":
        return {"status": "unavailable", "reason": "malformed"}
    if data.get("baseline_for") != kind or data.get("scope") != RAW_SCOPES[kind] \
            or data.get("trial_limits") != baseline_limits(kind) \
            or data.get("repeats") != scope_repeats(RAW_SCOPES[kind]):
        return {"status": "unavailable", "reason": "kind"}
    if data.get("benchmark_set") != list(active()):
        return {"status": "unavailable", "reason": "benchmarks"}
    if data.get("round_subsets_sha256") != subsets_sha256(subsets_path):
        return {"status": "unavailable", "reason": "subsets"}
    if data.get("protocol_sha256") != protocol_sha256:
        return {"status": "unavailable", "reason": "protocol"}
    try:
        view = subsets_for(subsets, RAW_SCOPES[kind])
        by = index_records(expand(data["records"]), round_items(view), scope_repeats(RAW_SCOPES[kind]))
        values = raw_values(by, view)
    except (Infrastructure, KeyError, TypeError, AttributeError, ValueError):
        return {"status": "unavailable", "reason": "malformed"}
    if not _close(values, data.get("values")):
        return {"status": "unavailable", "reason": "malformed"}
    return {"status": "available", "values": values, "segment": data.get("segment")}


def raw_round(records: Iterable[Any], *, kind: str = "pilot-fast", subsets: Mapping[str, Any] | None = None,
              baseline: Mapping[str, Any] | None = None, audit_summary: Mapping[str, Any] | None = None,
              extras: Mapping[str, Any] | None = None) -> dict:
    """A raw round on the pilot-fast set, the mini 50 with ``FAST_REPEATS``
    (3) attempts per item and all 89 TB2.1 tasks with 5 (``subsets`` is
    ``subsets_for(..., "fast")``): a pilot fast round of the candidate
    (``kind`` ``pilot-fast``) with ``baseline`` from ``raw_baseline_status``,
    or the released checkpoint's own round (``kind`` ``released``, no
    baseline). Decision 28 a: no raw round evaluates the SWE-V round subset
    of held out items. A first (the mean over the attempts of the per
    attempt accuracy) with its standard error across items and the per
    attempt accuracies, then T over all trials; never T0, tau or S. The
    reward file of a pilot fast round holds raw A (``reward_is``
    ``raw_A``)."""
    if kind not in RAW_KINDS:
        raise Infrastructure("raw rounds are pilot fast rounds or the released model's own round")
    if kind == "released" and baseline is not None:
        raise Infrastructure("the released model's own raw round has no baseline")
    subsets = subsets or subsets_for(load_round_subsets(), "fast")
    scope = scope_of(subsets)
    if scope != "fast":
        raise Infrastructure(f"a raw round ({kind}) evaluates the pilot-fast set, never the round subset")
    bs = active()
    repeats = scope_repeats(scope)
    by = index_records(normalize_records(records), round_items(subsets), repeats)
    values = raw_values(by, subsets)
    checked = check_extras(extras)
    report: dict[str, Any] = {"A": values["A"]}
    for b in bs:
        report[f"A_{b}"] = values["benchmarks"][b]["A"]
    for b in bs:
        report[f"se_A_{b}"] = a_standard_error(by[b])
    report["se_A"] = combined_se({b: report[f"se_A_{b}"] for b in bs})
    for b in bs:
        report[f"attempts_A_{b}"] = attempt_accuracies(by[b])
    for b in bs:
        report[f"T_{b}"] = values["benchmarks"][b]["T"]
    released = None
    status = None
    if kind in RAW_RUN_KINDS:
        status = dict(baseline or {"status": "unavailable", "reason": "missing"})
        if status.get("status") == "available":
            v = status["values"]
            released = {"A": v["A"], **{f"A_{b}": v["benchmarks"][b]["A"] for b in bs},
                        **{f"T_{b}": v["benchmarks"][b]["T"] for b in bs},
                        "dA": values["A"] - v["A"],
                        **{f"dT_{b}": values["benchmarks"][b]["T"] - v["benchmarks"][b]["T"] for b in bs}}
        elif status.get("status") != "unavailable" or not re.fullmatch(r"[a-z_]+", str(status.get("reason"))):
            raise Infrastructure("malformed raw baseline status")
    report.update({
        "released": released,
        "released_status": None if status is None else ({"status": "available"} if released is not None
                                                        else {"status": "unavailable", "reason": status["reason"]}),
        "kind": "raw", "raw_kind": kind, "run_kind": kind if kind in RAW_RUN_KINDS else None, "scope": scope,
        "benchmark_set": list(bs),
        "items": {b: values["benchmarks"][b]["items"] for b in bs},
        "benchmarks": values["benchmarks"], "groups": values["groups"],
        "tb_phase": phase_counts(by, checked),
        "audit": check_audit_summary(audit_summary),
        "extras": checked,
        "reward": values["A"], "reward_is": "raw_A", "unofficial": True,
        "repeats": repeats,
        "note": "raw values: no calibration, no T0, no tau and no S; unofficial: the pilot-fast set (the mini "
                "dev set, 3 attempts per item, and all 89 TB2.1 tasks, 5 attempts each) with the official per "
                "trial limits",
    })
    return report


def raw_feedback_lines(report: Mapping[str, Any]) -> list[str]:
    """Public lines of a raw round; every line says ``raw``; A first; groups
    of at least 10 items; never S."""
    r = report
    if r.get("kind") != "raw" or "S" in r or "tau" in r:
        raise Infrastructure("raw feedback needs a raw report")
    bs = r["benchmark_set"]
    lines = [f"d153 raw round A={_f(r['A'])} {_accuracy_part(r, bs)} {_tokens_part(r, bs)} kind={r['raw_kind']}"]
    if r["raw_kind"] in RAW_RUN_KINDS:
        if r["released"] is not None:
            rel = r["released"]
            lines.append(f"d153 raw released A={_f(rel['A'])} {_accuracy_part(rel, bs)} {_tokens_part(rel, bs)} "
                         f"dA={rel['dA']:+.2f}")
        else:
            lines.append(f"d153 raw released status=unavailable reason={r['released_status']['reason']}")
    lines += _accuracy_lines(r, "d153 raw", raw=True)
    for b in r["benchmark_set"]:
        s = r["benchmarks"][b]
        lines.append(f"d153 raw tokens {b} T={s['T']:.0f} median={s['median_tokens']:.0f} p90={s['p90_tokens']:.0f}")
    return lines + _common_lines(r, "d153 raw")


_NUM = r"-?\d+(?:\.\d+)?"
_NAME = r"[a-z0-9_+.-]+"
_TOKENS = r"( T_(swe|tb)=\d+)+"
_ACCURACIES = r"( A_(swe|tb)=-?\d+(?:\.\d+)?)+"
_AUDIT = (r"audit tb21 group=[a-z_]+ items=\d+ withheld$",
          r"audit tb21 group=[a-z_]+ items=\d+ trials=\d+ lookup=\d+ tamper=\d+ notes=\d+$")
LINE_PATTERNS = tuple(re.compile(p) for p in (
    rf"^d153 round A={_NUM}{_ACCURACIES} A0={_NUM} dA=[+-]\d+\.\d{{2}} S={_NUM} kind=official$",
    rf"^d153 accuracy (swe|tb) A={_NUM} A0={_NUM} items=\d+ se={_NUM}$",
    rf"^d153 accuracy tb A={_NUM} A0={_NUM} tasks=\d+ attempts=\d+ se={_NUM}$",
    rf"^d153 attempts tb( A\d+={_NUM})+$",
    r"^d153( raw)? denied tb attempts=\d+$",
    r"^d153( raw)? infrastructure tb missing=\d+ unscanned=\d+ retries=\d+$",
    rf"^d153 tokens (swe|tb) T=\d+ T0=\d+ median=\d+ p90=\d+$",
    rf"^d153 score S={_NUM} formula=(A|mean\(A_swe,A_tb\))( tau_(swe|tb)={_NUM})+ tau_is=reported_only$",
    rf"^d153( raw)? group (swe|tb) name={_NAME} items=\d+ A={_NUM} T=\d+$",
    rf"^d153( raw)? outcomes (swe|tb)( [a-z_]+=\d+)+$",
    rf"^d153( raw)? infra( [a-z0-9_]+={_NUM})+$",
    r"^d153( raw)? envs benchmark=(swe|tb) phase=(agent|verify|stateful) network=(none|public) count=\d+$",
    rf"^d153 raw round A={_NUM}{_ACCURACIES}{_TOKENS} kind=(pilot-fast|released)$",
    rf"^d153 raw released A={_NUM}{_ACCURACIES}{_TOKENS} dA=[+-]\d+\.\d{{2}}$",
    r"^d153 raw released status=unavailable reason=[a-z_]+$",
    r"^d153 raw accuracy (swe|tb) A=" + _NUM + r" items=\d+ trials=\d+ se=" + _NUM + "$",
    r"^d153 raw attempts (swe|tb) attempts=\d+( A\d+=" + _NUM + ")+$",
    r"^d153 raw tokens (swe|tb) T=\d+ median=\d+ p90=\d+$",
    rf"^d153 measurement mode=(released|control|final) segment=[A-C]( (swe|tb)_items=\d+ (swe|tb)_trials=\d+)+"
    rf"( A={_NUM}( A_(swe|tb)={_NUM})+{_TOKENS})?$",
    rf"^d153 futility verdict=(STOP|CONTINUE)( (swe|tb)_A={_NUM} (swe|tb)_band={_NUM} (swe|tb)_ratio={_NUM})+$",
    *(r"^" + p for p in _AUDIT),
    *(r"^d153 raw " + p for p in _AUDIT),
))


def line_allowed(line: str) -> bool:
    return any(p.match(line) for p in LINE_PATTERNS)


# ---------------------------------------------------------------------------
# measurement modes (released, control, final segments)
# ---------------------------------------------------------------------------


def measurement_summary(mode: str, segment: str, records: Iterable[Any],
                        splits: Mapping[str, list[str]] | None = None) -> dict:
    """Checks one measurement segment and summarizes it (the benchmarks the
    segment carries). Released and control segments publish A (released
    model or control, operator runs); final segments publish counts only.
    Released segment A adds the futility verdict."""
    splits = splits or load_splits()
    by = segment_index({"mode": mode, "segment": segment, "records": list(records)}, splits)
    plan = segment_plan(mode, segment)
    bs = [b for b in active() if b in plan]
    out: dict[str, Any] = {"mode": mode, "segment": segment, "benchmark_set": bs,
                           "items": {b: len(by[b]) for b in bs},
                           "trials": {b: sum(len(v) for v in by[b].values()) for b in bs}}
    if mode in ("released", "control"):
        stats = {b: bench_stats(b, by[b], plan[b], headline=False) for b in bs}
        head: dict[str, Any] = {"A": pooled(stats, benchmarks=bs)["A"]}
        head.update({f"A_{b}": stats[b]["A"] for b in bs})
        head.update({f"T_{b}": stats[b]["T"] for b in bs})
        out = {**head, **out}
    if mode == "released" and segment == "A":
        out["futility"] = futility(by)
    return out


def measurement_lines(summary: Mapping[str, Any]) -> list[str]:
    s = summary
    bs = s["benchmark_set"]
    line = f"d153 measurement mode={s['mode']} segment={s['segment']}" + "".join(
        f" {b}_items={s['items'][b]} {b}_trials={s['trials'][b]}" for b in bs)
    if "A" in s:
        line += f" A={_f(s['A'])}" + "".join(f" A_{b}={_f(s['A_' + b])}" for b in bs) + " " + _tokens_part(s, bs)
    lines = [line]
    if "futility" in s:
        f = s["futility"]
        lines.append(f"d153 futility verdict={f['verdict']}" + "".join(
            f" {b}_A={_f(f[b]['A'])} {b}_band={_f(f[b]['band'], 1)} {b}_ratio={_f(f[b]['ratio'], 3)}" for b in bs))
    return lines


# ---------------------------------------------------------------------------
# gate freeze (decision 8, review R3)
# ---------------------------------------------------------------------------


def gate_variant(record: Mapping[str, Any], segment: str | None) -> str:
    v = record.get("variant") or (segment if segment in GATE_VARIANTS else None)
    if v not in GATE_VARIANTS:
        raise Infrastructure("a gate record names no gold or empty variant")
    return v


def gate_rewards(measurements: Sequence[Mapping[str, Any]], full_ids: Iterable[str]) -> dict[tuple[str, str], float]:
    full = set(full_ids)
    out: dict[tuple[str, str], float] = {}
    for m in measurements:
        for raw in m["records"]:
            d = record_dict(raw)
            if BENCH_ALIASES.get(d.get("benchmark")) != "swe":
                continue
            r = normalize_record(d)
            key = (r["item"], gate_variant(d, m.get("segment")))
            if r["item"] not in full:
                raise Infrastructure("a gate record names an unknown SWE-V instance")
            if key in out:
                raise Infrastructure("a gate verify appears twice")
            out[key] = r["reward"]
    missing = 2 * len(full) - len(out)
    if missing:
        raise Infrastructure(f"gate records miss {missing} of {2 * len(full)} verifies")
    return out


def gate_public_verify(offline: Mapping[tuple[str, str], float], online: Mapping[tuple[str, str], float],
                       allowed: Iterable[str], full_ids: Iterable[str]) -> dict:
    """Instances whose gold verify fails offline but passes online need a
    public verify; any other offline versus online difference, and any empty
    pass, is an anomaly to diagnose. Ids outside the approved set are
    ``foreign``: the caller refuses and writes nothing."""
    allowed = set(allowed)
    need, anomalies, gold_both = [], [], []
    for i in sorted(set(full_ids)):
        g_off, g_on = offline[(i, "gold")], online[(i, "gold")]
        e_off, e_on = offline[(i, "empty")], online[(i, "empty")]
        if g_off <= 0 < g_on:
            need.append(i)
        elif g_off > 0 >= g_on:
            anomalies.append({"id": i, "kind": "gold passes offline but fails online"})
        elif g_off <= 0 and g_on <= 0:
            gold_both.append(i)
        if e_off > 0 or e_on > 0:
            anomalies.append({"id": i, "kind": "empty patch passes" + (" offline" if e_off > 0 else "")
                              + (" online" if e_on > 0 else "")})
    return {"public_verify": need, "foreign": sorted(set(need) - allowed), "anomalies": anomalies,
            "gold_fails_both": gold_both, "allowed": sorted(allowed),
            "counts": {"instances": len(set(full_ids)), "need_public": len(need), "anomalies": len(anomalies),
                       "gold_fails_both": len(gold_both)}}


# ---------------------------------------------------------------------------
# FINAL report and paired assessment (DESIGN_v3 3.3, 8.4, 8.7)
# ---------------------------------------------------------------------------


def final_report(merged: Mapping[str, Any], refs_full: Mapping[str, Any], *,
                 tb_meta: Mapping[str, Mapping[str, str]] | None = None, harness_max: float | None = None) -> dict:
    """FINAL S (A, decision 35; tau reported only) with A first, the
    reference's intervals (SWE-V, NeMo Evaluator's), pass@5, the base versus
    candidate point (decision 1); with TB2.1 in the set also TB2.1 without
    the decayed tasks (``tb_meta`` then needed for its category groups)."""
    by = merged["records"]
    bs = active()
    stats = {b: bench_stats(b, by[b], merged["repeats"][b]) for b in bs}
    pool = pooled(stats, ref_T0(refs_full))
    groups_of = {"swe": lambda: swe_groups(by["swe"]), "tb": lambda: tb_groups(by["tb"], tb_meta or {})}
    if "tb" in bs and tb_meta is None:
        raise Infrastructure("a FINAL with TB2.1 needs the TB2.1 task metadata")
    groups = group_stats(by, {b: groups_of[b]() for b in bs})
    report: dict[str, Any] = {"A": pool["A"]}
    report.update({f"A_{b}": stats[b]["A"] for b in bs})
    report.update({f"se_A_{b}": a_standard_error(by[b]) for b in bs})
    report["se_A"] = combined_se({b: report[f"se_A_{b}"] for b in bs})
    report.update({f"T_{b}": stats[b]["T"] for b in bs})
    report.update({
        "tau": pool["tau"], "tau_is": "reported_only", "S": pool["S"],
        "base": {"A0": refs_full["A0"], **{f"A0_{b}": 100 * refs_full[f"A0_{KEY[b]}"] for b in bs},
                 **{f"T0_{b}": refs_full[f"T0_{KEY[b]}"] for b in bs}},
        "pareto": {"candidate": {"A": pool["A"], **{f"T_{b}": stats[b]["T"] for b in bs}},
                   "base": {"A": refs_full["A0"], **{f"T_{b}": refs_full[f"T0_{KEY[b]}"] for b in bs}}},
        "nel": {b: stats[b]["nel"] for b in bs if "nel" in stats[b]},
        "benchmark_set": list(bs),
        "repeats": dict(merged["repeats"]),
        "items": {b: stats[b]["items"] for b in bs},
    })
    if "tb" in bs:
        kept = {i: [r["reward"] for r in recs] for i, recs in by["tb"].items() if i not in DECAYED_TB}
        report["tb_without_decayed"] = {"A": mean_reward_A(kept), "items": len(kept)}
        report["tb_attempts"] = attempt_accuracies(by["tb"])
    report.update({
        "groups": groups,
        "outcomes": {b: stats[b]["outcomes"] for b in bs},
        "harness_max": harness_max,
        "candidate_sha256": merged["candidate_sha256"], "protocol_sha256": merged["protocol_sha256"],
        "C_star": merged["C_star"],
        "comparability": "FINAL is on the 450 held out SWE-V items and all 89 TB2.1 tasks; compare it only "
                         "with the released model's own 450 x 5 and 89 x 5 values, never with the card's numbers",
        "formula": SCORE_FORMULA,
    })
    return report


def paired_bootstrap(candidate: Mapping[str, Mapping[str, list[dict]]], reference: Mapping[str, Mapping[str, list[dict]]],
                     replicates: int | None = None, seed: int | None = None) -> dict:
    """Paired item bootstrap (items resampled with all their repeats kept
    together, the same items for candidate and reference), per benchmark and
    pooled with the score's equal weights; 95 percent percentile intervals.
    Pooled tau is positive when the candidate uses fewer tokens."""
    replicates = BOOTSTRAP_REPLICATES if replicates is None else replicates
    seed = BOOTSTRAP_SEED if seed is None else seed
    bs = active()
    pairs = {b: _pairs(_per_item(candidate[b]), _per_item(reference[b])) for b in bs}
    w = {b: 1.0 / len(bs) for b in bs}
    point, reps = _paired_resample(pairs, replicates, seed)

    def pooled_of(est: Mapping[str, tuple]) -> tuple[float, float]:
        dA = sum(w[b] * (est[b][0] - est[b][1]) for b in bs)
        tau = sum(w[b] * math.log2(max(est[b][3], 1) / max(est[b][2], 1)) for b in bs)
        return dA, tau

    result: dict[str, Any] = {}
    for b in bs:
        ac, ar, tc, tr = point[b]
        result[b] = {
            "candidate_A": ac, "reference_A": ar, "delta_A": ac - ar,
            "delta_A_95pct": interval([r[b][0] - r[b][1] for r in reps]),
            "candidate_T": tc, "reference_T": tr, "delta_T": tc - tr,
            "delta_T_95pct": interval([r[b][2] - r[b][3] for r in reps]),
        }
    dA, tau = pooled_of(point)
    values = [pooled_of(r) for r in reps]
    result["pooled"] = {"delta_A": dA, "delta_A_95pct": interval([v[0] for v in values]),
                        "tau": tau, "tau_95pct": interval([v[1] for v in values]), "weights": w}
    result["replicates"], result["seed"] = replicates, seed
    return result


def assessment(final_records: Mapping[str, Mapping[str, list[dict]]], calibration: Mapping[str, Any],
               splits: Mapping[str, list[str]]) -> dict:
    """DESIGN_v3 8.7 against the released (held out 450 x 5) and the control
    (450 x 3) references of the frozen calibration (with TB2.1 in the set
    also 89 x 8 and 89 x 5)."""
    if calibration.get("run_kind") != "official":
        raise Infrastructure("assessment needs the official calibration")
    items = heldout_items(splits)
    released = index_records(expand(calibration["released"]), mode_items("released", splits),
                             total_repeats("released"))
    released = {b: restrict(released[b], items[b]) for b in active()}
    control = index_records(expand(calibration["control"]), mode_items("control", splits), total_repeats("control"))
    return {
        "method": "paired item bootstrap, items resampled with all their repeats kept together; "
                  f"{BOOTSTRAP_REPLICATES} replicates, seed {BOOTSTRAP_SEED}; 95 percent percentile intervals",
        "released": paired_bootstrap(final_records, released),
        "control": paired_bootstrap(final_records, control),
        "interpretation": "Assess accuracy and token intervals against both references; "
                          "S alone does not establish Pareto dominance.",
    }


def main(argv: Sequence[str] | None = None) -> int:
    """Operator helper: ``python3 evaluator.py identity`` prints the protocol
    identity of this tree. The Judge entry point is ``judge.py``."""
    args = list(sys.argv[1:] if argv is None else argv)
    if args[:1] != ["identity"]:
        print("evaluator.py is a library of the Judge; operator commands live in setup/prepare.py", file=sys.stderr)
        return 2
    comps = protocol_components(strict=False)
    out = {"protocol_sha256": None if comps.get("missing") else identity_of(comps), "missing": comps.get("missing", []),
           "work_sha256": work_identity()}
    print(json.dumps(out, indent=1))
    return 0 if out["protocol_sha256"] else 1


if __name__ == "__main__":
    sys.exit(main())
