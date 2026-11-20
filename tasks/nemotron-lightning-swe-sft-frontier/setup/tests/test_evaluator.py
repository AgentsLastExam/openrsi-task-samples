"""WP8 tests: score, feedback, round subsets, calibration format 4, protocol
identity, FINAL merge, assessment, gate freeze and the interim futility stop
(``tests/evaluator.py``, ``setup/prepare.py``, ``tests/assets/round-subsets.json``),
with the v3 benchmark set (V3_PLAN.md WP-v3-5: SWE-bench Verified and
Terminal-Bench 2.1, A the equal weight mean of the SWE-V pass@1 and the TB2.1
avg@5, standard errors per benchmark and combined; all 89 TB2.1 tasks x 5 in
every round and in the last segment of each measurement run), the single
benchmark paths under the set reduced by the test (``swe_only``), the pilot
fast rounds of decisions 25, 26 and 30 (the mini 50, 3 attempts per item with
the official limits, and the 89 TB2.1 tasks x 5; A as the mean over the
attempts with its standard error across items, the released model's raw
baseline on it and the rehearsal command), and decision 28 a: the run kinds
pilot and pilot-raw, the pilot calibration and every raw round on the held
out round subset are retired and refused.

Run from the task root: ``python -m pytest setup/tests/test_evaluator.py``.
Offline, on synthetic trial records. Most tests replace NeMo Evaluator's
pass@1 by a hand implementation (mean over items of c_i / n_i, rounded to 4
decimals); the tests marked by their name ``nel`` check that hand value
against NeMo Evaluator 230c8411 itself when it is importable here (and scipy
for n > 1). Opt in elsewhere: ``D153_NEL_PYTHON`` names an interpreter of the
Judge's NeMo Evaluator venv; the NeMo Evaluator tests then run in it.
"""

from __future__ import annotations

import ast
import hashlib
import importlib.util
import io
import json
import math
import os
import re
import shutil
import statistics
import subprocess
import sys
import tokenize
from pathlib import Path

import pytest

sys.dont_write_bytecode = True

ROOT = Path(__file__).resolve().parents[2]
TESTS = ROOT / "tests"
SETUP = ROOT / "setup"
ASSETS = TESTS / "assets"
if str(TESTS) not in sys.path:
    sys.path.insert(0, str(TESTS))

import evaluator as ev  # noqa: E402
import shards  # noqa: E402
import tb21  # noqa: E402
from integrity import Infrastructure  # noqa: E402


def _load_prepare():
    spec = importlib.util.spec_from_file_location("d153_prepare", SETUP / "prepare.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


prepare = _load_prepare()

NEL_OK = importlib.util.find_spec("nemo_evaluator") is not None
SCIPY_OK = importlib.util.find_spec("scipy") is not None
REAL_PASS1 = ev.nel_pass1
REAL_HEADLINE = ev.nel_headline
SPLITS = ev.load_splits()
SUBSETS = ev.load_round_subsets()
TB_META = ev.tb_metadata()
PROTO = "a" * 64
CAND = "c" * 64
CARD_P = {"swe": 0.5156, "tb": 0.2458}
TOK = {"swe": 20000, "tb": 50000}
OWN_FILES = [TESTS / "evaluator.py", SETUP / "prepare.py", Path(__file__)]
SWE_ROUND_IDS_SHA256 = "0dfe30e7177719bb6d5341aa054de0f04964150deece19088a7512b518529fc1"  # unchanged by decision 22
FAST_SWE_IDS_SHA256 = "ee9f2273637b18488018603dfa222f6cca73e6f62ede44b2ef6cf9245ccc471f"  # decisions 26 and 30: the mini 50
FAST = ev.subsets_for(SUBSETS, "fast")
QUICK = {"max_iterations": 50, "run_timeout": 1800, "cmd_timeout": 900}  # the pilot limits before P2


def hand_pass1(per_problem):
    values = [sum(1 for r in rs if r > 0) / len(rs) for rs in per_problem.values()]
    return round(sum(values) / len(values), 4)


def hand_headline(per_problem, n_repeats):
    return {"pass@1": {"value": hand_pass1(per_problem)}}


@pytest.fixture(autouse=True)
def fake_nel(monkeypatch):
    """Hand pass@1 for the logic tests (``test_nel_*`` call the real functions)."""
    monkeypatch.setattr(ev, "nel_pass1", hand_pass1)
    monkeypatch.setattr(ev, "nel_headline", hand_headline)


@pytest.fixture
def tb_set():
    """The v3 set (SWE-V and TB2.1) with the committed round subsets."""
    assert shards.ACTIVE_BENCHMARKS == ("swe", "tb")
    return SUBSETS


@pytest.fixture
def swe_only(monkeypatch):
    """The benchmark set reduced to SWE-V (v2's decision 22): the single
    benchmark paths, with the round subsets that set would generate."""
    monkeypatch.setattr(shards, "ACTIVE_BENCHMARKS", ("swe",))
    return prepare.make_round_subsets(SPLITS, None, prepare.DEFAULT_SEED, ev.sha256_file(ASSETS / "splits.json"))


def u(*parts) -> float:
    return int(hashlib.sha256("|".join(map(str, parts)).encode()).hexdigest()[:12], 16) / 16 ** 12


def make_records(sets, repeats, p=None, tok=None, salt="", start=None, category=None):
    p, tok = p or CARD_P, tok or TOK
    out = []
    for b, items in sets.items():
        for i in items:
            for k in range(repeats[b]):
                rep = k + (start or {}).get(b, 0)
                out.append({"benchmark": b, "item": i, "repeat": rep,
                            "reward": 1 if u(salt, b, i, rep) < p[b] else 0,
                            "tokens": tok[b] + int(u(salt, "t", b, i, rep) * 1000),
                            "error_category": category})
    return out


def measurement(mode, seg, *, p=None, tok=None, salt="", protocol=PROTO, c_star=75, candidate=CAND,
                global_repeats=False, params=None):
    plan = ev.segment_plan(mode, seg)  # only the benchmarks the segment carries (TB2.1 in the last one)
    start = None
    if global_repeats:
        start = {b: 0 for b in ev.active()}
        for s in ev.SEGMENT_PLANS[mode]:
            if s == seg:
                break
            for b in ev.active():
                start[b] += ev.segment_plan(mode, s).get(b, 0)
    recs = make_records(ev.mode_items(mode, SPLITS, plan), plan, p, tok, salt + mode + seg, start)
    m = {"format": 3, "mode": mode, "segment": seg, "protocol_sha256": protocol, "C_star": c_star,
         "shard_plan": {"swe": 5}, "candidate_sha256": candidate, "records": recs, "attempts_summary": {},
         "work_sha256": "e" * 64}
    if params is not None:
        m["protocol_params"] = params
    return m


# The load measurement on H200 (vLLM 0.26.0, TP2 engine, multi turn loop
# workload, 2026-10-05): per stream decode rates by streams per engine.
PROBE_LOAD = {"8": {"streams": 32, "completed": 32, "decode_tps_median": 170.301},
              "12": {"streams": 48, "completed": 48, "decode_tps_median": 126.362},
              "16": {"streams": 64, "completed": 64, "decode_tps_median": 113.834},
              "19": {"streams": 76, "completed": 76, "decode_tps_median": 100.578}}


def probe_measurement(protocol=PROTO, load=None, segment="20261006T000000Z", without_gate=None):
    return {"format": 3, "mode": "probe", "segment": segment, "protocol_sha256": protocol, "C_star": None,
            "shard_plan": {}, "candidate_sha256": None, "records": [], "attempts_summary": {},
            "probe": {"parity": {}, "load": load or PROBE_LOAD, "load_difference": None,
                      "identity_without_gate_outputs": without_gate}, "work_sha256": "f" * 64}


def write_run(root: Path, measurements) -> Path:
    for n, m in enumerate(measurements):
        d = root / "judge-rounds" / str(n + 1) / "workspace" / ".d153"
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{m['mode']}-{m['segment']}.json").write_text(json.dumps(m))
    return root


@pytest.fixture
def assets(tmp_path):
    """A private copy of the assets prepare.py reads and writes."""
    a = tmp_path / "assets"
    a.mkdir()
    for name in ("splits.json", "round-subsets.json", "network-grade.json", "network-grade-allowed.json",
                 "images.json"):
        shutil.copy2(ASSETS / name, a / name)
    (a / "harbor").symlink_to(ASSETS / "harbor")
    # calibration comes after the gate: the copy holds a gate frozen list
    grade = json.loads((a / "network-grade.json").read_text())
    grade.update(status="frozen", source="test fixture: gate frozen")
    (a / "network-grade.json").write_text(json.dumps(grade))
    return a


def run_prepare(assets_dir, *argv):
    return prepare.main(["--assets", str(assets_dir), *map(str, argv)])


def released_run(tmp_path, p=None, tok=None, salt="r", params=None, timeouts=None, probe=True):
    """The released run's three segments and, as in M2, the probe round's
    load measurement. ``timeouts`` = (share, tokens) marks that share of the
    trials as solve timeouts with that many counted tokens."""
    ms = [measurement("released", s, p=p, tok=tok, salt=salt, params=params) for s in "ABC"]
    if timeouts:
        share, tokens = timeouts
        for m in ms:
            for r in m["records"]:
                if u("timeout", salt, r["benchmark"], r["item"], r["repeat"]) < share:
                    r["error_category"], r["tokens"] = "solve_timeout", tokens
    if probe:
        ms.append(probe_measurement())
    return write_run(tmp_path / f"run-released-{salt}", ms)


def control_run(tmp_path, salt="k", params=None, protocol=PROTO):
    ms = [measurement("control", s, p={"swe": 0.45, "tb": 0.2}, salt=salt, candidate="d" * 64, params=params,
                      protocol=protocol) for s in "AB"]
    return write_run(tmp_path / f"run-control-{salt}", ms)


def control_args(tmp_path, salt="k", params=None, protocol=PROTO):
    """The control run and its choice that every (official) freeze needs."""
    return [control_run(tmp_path, salt=salt, params=params, protocol=protocol), "--control-choice",
            choice_file(tmp_path)]


def choice_file(tmp_path, variant="lora"):
    p = tmp_path / "choice.json"
    p.write_text(json.dumps({"variant": variant, "configuration_sha256": "e" * 64, "model_files": {"a": "b"}}))
    return p


@pytest.fixture
def few_replicates(monkeypatch):
    monkeypatch.setattr(ev, "BOOTSTRAP_REPLICATES", 200)


# ---------------------------------------------------------------------------
# Formula (decisions 1 and 35) and pooling
# ---------------------------------------------------------------------------


def test_score_is_the_resolve_rate_alone():
    """Decision 35 (2026-10-09): S = A; decision 1's token term is suspended,
    so tau is reported only and never moves S, whatever its value."""
    for A in (0.0, 41.333333333333336, 50.0, 100.0):
        assert ev.score_value(A) == A
    assert ev.SCORE_FORMULA == "S = A"
    assert not hasattr(ev, "TOKEN_POINTS") and not hasattr(ev, "TAU_CAP") and not hasattr(ev, "TAU_FLOOR")


def test_swe_only_a_is_the_swe_pass1_without_pooling(swe_only):
    """With one benchmark in the set (v2's decision 22) A is its own A and
    tau its own log2 ratio; values of a benchmark outside the set are not used."""
    assert ev.active() == ("swe",) == shards.ACTIVE_BENCHMARKS
    stats = {"swe": {"items": 150, "A": 41.333333333333336, "T": 10000.0}, "tb": {"items": 30, "A": 20.0, "T": 1.0}}
    out = ev.pooled(stats, {"swe": 20000.0, "tb": 1e9})
    assert out["A"] == 41.333333333333336 and out["weights"] == {"swe": 1.0}
    assert out["tau"] == 1.0 and out["S"] == 41.333333333333336  # tau reported only (decision 35)
    assert ev.pooled({"swe": {"items": 450, "A": 51.2, "T": 1.0}})["A"] == 51.2
    with pytest.raises(Infrastructure):
        ev.pooled(stats, {"swe": 0.0})


def test_pooled_equal_weights_tau_and_score(tb_set):
    """V3_PLAN.md "Score": A = (A_swe + A_tb) / 2 whatever the item counts,
    tau the equal weight mean of the log2 ratios (reported only), S = A."""
    stats = {"swe": {"items": 150, "A": 40.0, "T": 10000.0}, "tb": {"items": 89, "A": 20.0, "T": 40000.0}}
    out = ev.pooled(stats, {"swe": 20000.0, "tb": 20000.0})
    assert list(out)[0] == "A" and out["weights"] == {"swe": 0.5, "tb": 0.5}
    assert out["A"] == pytest.approx(30.0)
    assert out["tau"] == pytest.approx(0.5 * 1 + 0.5 * -1)
    assert out["S"] == out["A"]  # decision 35: tau is reported only
    grown = ev.pooled({b: {**stats[b], "T": 4 * 20000.0} for b in stats}, {"swe": 20000.0, "tb": 20000.0})
    assert grown["tau"] == pytest.approx(-2.0) and "tau_used" not in grown
    assert grown["S"] == grown["A"]  # token growth costs nothing
    zero = ev.pooled({b: {**stats[b], "T": 0.0} for b in stats}, {"swe": 1024.0, "tb": 1024.0})
    assert zero["tau"] == pytest.approx(10.0) and zero["S"] == zero["A"]  # and savings earn nothing
    with pytest.raises(Infrastructure):
        ev.pooled(stats, {"swe": 0.0, "tb": 1.0})
    with pytest.raises(Infrastructure):
        ev.pooled(stats, {"swe": float("inf"), "tb": 1.0})
    # one benchmark of the pair on its own (a segment that carries SWE-V only)
    assert ev.pooled(stats, benchmarks=["swe"])["A"] == 40.0


def test_full_set_weights_match_design(tb_set):
    stats = {"swe": {"items": 450, "A": 51.0, "T": 1.0}, "tb": {"items": 89, "A": 24.0, "T": 1.0}}
    assert ev.pooled(stats)["A"] == pytest.approx((51.0 + 24.0) / 2)


def test_tb_accuracy_is_the_mean_reward_and_its_standard_error():
    """V3_PLAN.md: A_tb = 100 x the mean verifier reward over all attempts
    (avg@5; a fractional reward counts as itself), se_tb = 100 x the sample
    standard deviation of the per task mean rewards over sqrt(n), and
    se_A = sqrt(se_swe^2 + se_tb^2) / 2."""
    by = {f"t{n}": [{"repeat": k, "reward": [1.0, 0.0, 0.5, 1.0, 0.0][(n + k) % 5] if n < 10 else 0.0,
                     "tokens": 1, "error_category": None} for k in range(5)] for n in range(20)}
    means = [statistics.fmean(r["reward"] for r in recs) for recs in by.values()]
    stats = ev.bench_stats("tb", by, 5)
    assert stats["A"] == pytest.approx(100 * statistics.fmean(means)) == pytest.approx(25.0)
    assert "nel" not in stats and stats["pass1"] == pytest.approx(0.25)
    se = ev.a_standard_error(by)
    assert se == pytest.approx(100 * statistics.stdev(means) / math.sqrt(20))
    assert ev.attempt_accuracies(by) == pytest.approx([25.0] * 5)
    assert ev.combined_se({"swe": 3.0, "tb": 4.0}) == pytest.approx(2.5)
    assert ev.combined_se({"swe": 4.0}) == 4.0
    with pytest.raises(Infrastructure):
        ev.combined_se({})
    # a SWE-V reward stays binary; a TB2.1 reward must lie in [0, 1]
    base = {"benchmark": "tb", "item": "x", "repeat": 0, "tokens": 0, "error_category": None}
    assert ev.normalize_record({**base, "reward": 0.5})["reward"] == 0.5
    for bad in (1.5, -0.1, float("nan"), True):
        with pytest.raises(Infrastructure):
            ev.normalize_record({**base, "reward": bad})
    with pytest.raises(Infrastructure):
        ev.normalize_record({**base, "benchmark": "swe", "reward": 0.5})
    # the two zero scored kinds of the phase are known outcome categories
    assert {"denied", "infrastructure", "output_limit", "refusal"} <= set(ev.KNOWN_CATEGORIES)


# ---------------------------------------------------------------------------
# NeMo Evaluator's pass@1 against hand fixtures
# ---------------------------------------------------------------------------

FIXTURES = [
    ({"a": [1.0], "b": [0.0], "c": [1.0]}, 1, 0.6667),
    ({"a": [1, 0, 0, 1, 1], "b": [0, 0, 0, 0, 0], "c": [1, 1, 1, 1, 1]}, 5, round((0.6 + 0 + 1) / 3, 4)),
    ({"x": [1, 0, 0, 0, 0, 0, 0, 1], "y": [0] * 8, "z": [1] * 7 + [0], "w": [1] * 8}, 8,
     round((2 / 8 + 0 + 7 / 8 + 1) / 4, 4)),
]


@pytest.mark.parametrize("per_problem,n,expected", FIXTURES)
def test_hand_fixture_values(per_problem, n, expected):
    assert hand_pass1(per_problem) == expected


@pytest.mark.skipif(not NEL_OK, reason="NeMo Evaluator 230c8411 is not importable here")
@pytest.mark.parametrize("per_problem,n,expected", FIXTURES)
def test_nel_pass1_equals_hand_fixtures(per_problem, n, expected):
    assert REAL_PASS1(per_problem) == expected
    if n > 1 and not SCIPY_OK:
        pytest.skip("scipy (NeMo Evaluator's stats extra) is needed for intervals over repeats")
    metrics = REAL_HEADLINE(per_problem, n)
    assert metrics["pass@1"]["value"] == expected
    assert json.loads(json.dumps(metrics)) == metrics  # plain JSON values
    if n > 1:
        assert f"pass@{n}" in metrics and "ci_lower" in metrics["pass@1"]


@pytest.mark.skipif(not NEL_OK, reason="NeMo Evaluator 230c8411 is not importable here")
def test_nel_pass1_matches_headline_on_random_sets():
    for seed in range(3):
        per_problem = {f"p{i}": [float(u(seed, i, k) < 0.4) for k in range(1)] for i in range(150)}
        assert REAL_PASS1(per_problem) == REAL_HEADLINE(per_problem, 1)["pass@1"]["value"] \
            == hand_pass1(per_problem)


@pytest.mark.skipif(not NEL_OK, reason="NeMo Evaluator 230c8411 is not importable here")
def test_nel_refuses_fractional_rewards():
    with pytest.raises(Infrastructure):
        REAL_PASS1({"a": [0.5], "b": [1.0]})


@pytest.mark.skipif(NEL_OK or not os.environ.get("D153_NEL_PYTHON"),
                    reason="NeMo Evaluator is importable here, or D153_NEL_PYTHON is not set")
def test_nel_suite_in_nel_python():
    python = os.environ["D153_NEL_PYTHON"]
    probe = subprocess.run([python, "-c", "import pytest, nemo_evaluator"], capture_output=True, text=True)
    if probe.returncode != 0:
        pytest.skip("D153_NEL_PYTHON cannot import pytest and nemo_evaluator")
    result = subprocess.run([python, "-B", "-m", "pytest", "-q", "-p", "no:cacheprovider", "-k", "nel",
                             str(Path(__file__))], cwd=ROOT, capture_output=True, text=True,
                            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
    assert result.returncode == 0, result.stdout[-3000:] + result.stderr[-1000:]


# ---------------------------------------------------------------------------
# Validity checks on trial records
# ---------------------------------------------------------------------------


def _round_records(subsets=None):
    """The trials of a round of the scope: one per SWE-V item of the round
    subset and 5 per TB2.1 task; 3 per SWE-V item of the pilot-fast set
    (decision 30) and 5 per TB2.1 task."""
    subsets = subsets or SUBSETS
    repeats = ev.scope_repeats(ev.scope_of(subsets))
    recs = make_records({b: subsets[b]["ids"] for b in ev.active()}, repeats,
                        p={"swe": 0.45, "tb": 0.3}, tok={"swe": 12000, "tb": 40000}, salt="round")
    return recs


BAD_FIELDS = [
    {"tokens": -1}, {"tokens": True}, {"tokens": 1.5}, {"tokens": "5"}, {"tokens": None},
    {"reward": 0.5}, {"reward": True}, {"reward": 2}, {"reward": None},
    {"repeat": -1}, {"repeat": True}, {"repeat": "0"},
    {"benchmark": "lcb"}, {"benchmark": "tb"}, {"item": ""}, {"error_category": 3}, {"error_category": "infra_error"},
]


@pytest.mark.parametrize("change", BAD_FIELDS)
def test_record_field_validity(change):
    recs = _round_records()
    recs[7] = {**recs[7], **change}
    with pytest.raises(Infrastructure) as info:
        ev.score_round(recs, {"round": REFS_ROUND}, subsets=SUBSETS)
    assert not any(i in str(info.value) for i in SUBSETS["swe"]["ids"])


def test_record_set_validity_never_names_items():
    good = _round_records()
    held_extra = next(i for i in SPLITS["heldout"] if i not in SUBSETS["swe"]["ids"])
    cases = [
        good[:-1],  # a missing item
        good + [dict(good[0])],  # a repeated (item, repeat)
        good + [{**good[0], "item": held_extra}],  # an item outside the subset
        good + [{**good[0], "repeat": 1}],  # two repeats of one item
        [{**r, "repeat": 1} if r is good[3] else r for r in good],  # repeat index not 0
    ]
    for recs in cases:
        with pytest.raises(Infrastructure) as info:
            ev.score_round(recs, {"round": REFS_ROUND}, subsets=SUBSETS)
        text = str(info.value)
        assert held_extra not in text and not any(i in text for i in SUBSETS["swe"]["ids"])


def test_dataclass_records_and_aliases_accepted():
    from dataclasses import dataclass

    @dataclass
    class TrialRecord:
        benchmark: str
        item: str
        repeat: int
        reward: float
        error_category: str | None
        session: str
        tokens: int
        group: str
        difficulty: str | None

    recs = [TrialRecord({"swe": "swebench", "tb": "tb21"}[r["benchmark"]], r["item"], r["repeat"], float(r["reward"]),
                        None, "s" * 16, r["tokens"], "g", None) for r in _round_records()]
    report = ev.score_round(recs, {"round": REFS_ROUND}, subsets=SUBSETS)
    assert report["items"] == {"swe": 150, "tb": 89} and report["benchmark_set"] == ["swe", "tb"]
    assert report["repeats"] == {"swe": 1, "tb": 5}


# ---------------------------------------------------------------------------
# Feedback groups of at least 10 items
# ---------------------------------------------------------------------------


def test_full_heldout_groups_match_design():
    groups = {k: len(v) for k, v in ev.swe_groups(SPLITS["heldout"]).items()}
    assert groups == {"django": 206, "sympy": 75, "matplotlib": 34, "scikit-learn": 32, "astropy": 22,
                      "xarray": 22, "pytest": 19, "sphinx": 19, "pylint": 10, "requests+seaborn+flask": 11}
    # V3_PLAN.md: TB2.1 feedback groups by task category, packed to at least 10 tasks
    assert {k: len(v) for k, v in ev.tb_groups(SPLITS["tb21"], TB_META).items()} == {
        "software-engineering": 26, "system-administration+data-science": 17, "scientific-computing+security": 16,
        "debugging+file-operations": 10,
        "data-processing+mathematics+model-training+machine-learning+data-querying+games+optimization"
        "+personal-assistant+video-processing": 20}


def test_pack_groups_edges():
    keys = {f"a{i}": "a" for i in range(12)} | {f"b{i}": "b" for i in range(6)} | {f"c{i}": "c" for i in range(5)} \
        | {f"d{i}": "d" for i in range(2)}
    g = ev.pack_groups(keys)
    assert {k: len(v) for k, v in g.items()} == {"a": 12, "b+c+d": 13}
    g = ev.pack_groups({f"a{i}": "a" for i in range(12)} | {f"b{i}": "b" for i in range(3)})
    assert {k: len(v) for k, v in g.items()} == {"a+b": 15}  # remainder joins the smallest own group
    with pytest.raises(ValueError):
        ev.pack_groups({f"a{i}": "a" for i in range(9)})
    with pytest.raises(Infrastructure):
        ev.check_groups({"x": [str(i) for i in range(9)]}, [str(i) for i in range(9)], "t")
    with pytest.raises(Infrastructure):
        ev.check_groups({"x": [str(i) for i in range(10)], "y": [str(i) for i in range(5, 15)]},
                        [str(i) for i in range(15)], "t")
    with pytest.raises(Infrastructure):
        ev.check_groups({"x": [str(i) for i in range(10)]}, [str(i) for i in range(11)], "t")


# ---------------------------------------------------------------------------
# Round subsets (decision 2)
# ---------------------------------------------------------------------------


def test_committed_subsets_regenerate_byte_for_byte():
    data = prepare.make_round_subsets(SPLITS, TB_META, prepare.DEFAULT_SEED, ev.sha256_file(ASSETS / "splits.json"))
    assert prepare.dumps(data) == (ASSETS / "round-subsets.json").read_bytes()
    with pytest.raises(prepare.PrepareError):  # the TB2.1 groups need the task metadata
        prepare.make_round_subsets(SPLITS, None, prepare.DEFAULT_SEED, ev.sha256_file(ASSETS / "splits.json"))
    assert run_prepare(ASSETS, "subsets", "--check") == 0


def test_subsets_counts_population_and_seed():
    s = SUBSETS
    assert s["seed"] == prepare.DEFAULT_SEED and s["format"] == 1
    assert s["benchmarks"] == ["swe", "tb"]  # V3_PLAN.md: SWE-V 150 and all 89 TB2.1 tasks
    assert len(s["swe"]["ids"]) == 150 and set(s["swe"]["ids"]) <= set(SPLITS["heldout"])
    assert not set(s["swe"]["ids"]) & set(SPLITS["mini"])
    # the same SWE-V ids as v2's subset (same seed and stratification)
    assert ev.ids_sha256(s["swe"]["ids"]) == SWE_ROUND_IDS_SHA256
    assert s["tb"]["ids"] == sorted(SPLITS["tb21"]) and s["tb"]["count"] == 89 and s["tb"]["attempts"] == 5
    assert ev.round_population("tb", SPLITS) == sorted(SPLITS["tb21"])
    assert "excluded" not in s["tb"] and s["tb"]["feedback_groups"] == ev.tb_groups(s["tb"]["ids"], TB_META)
    assert set(ev.DECAYED_TB) < set(ev.TB_ORACLE_EXCLUDED) and set(ev.TB_ORACLE_EXCLUDED) <= set(SPLITS["tb21"])


def test_tb_subset_comes_back_with_the_set_and_leaves_swe_unchanged(tmp_path, swe_only):
    """The SWE-V section is the same with and without TB2.1 in the set; the
    TB2.1 set is all 89 tasks, and a file without it (or a SWE-V only file
    under the v3 set) is refused."""
    assert swe_only["benchmarks"] == ["swe"] and swe_only["swe"] == SUBSETS["swe"] and "tb" not in swe_only
    path = tmp_path / "rs.json"
    path.write_bytes(prepare.dumps(swe_only))
    assert ev.load_round_subsets(path, SPLITS)["swe"]["count"] == 150
    with pytest.raises(Infrastructure):
        ev.load_round_subsets(ASSETS / "round-subsets.json", SPLITS)  # the committed file names TB2.1 too


def test_tb_round_set_is_all_89(tmp_path):
    path = tmp_path / "rs.json"
    with pytest.raises(Infrastructure):  # a SWE-V only file under the v3 set
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(shards, "ACTIVE_BENCHMARKS", ("swe",))
            only = prepare.make_round_subsets(SPLITS, None, prepare.DEFAULT_SEED)
        path.write_bytes(prepare.dumps(only))
        ev.load_round_subsets(path, SPLITS)
    for change in (lambda d: d["tb"]["ids"].pop(),
                   lambda d: d["tb"].__setitem__("count", 30),
                   lambda d: d["tb"]["feedback_groups"].__setitem__(
                       "software-engineering", d["tb"]["feedback_groups"]["software-engineering"][:9]),
                   lambda d: d["tb"].__setitem__("population_sha256", "0" * 64),
                   lambda d: d["pilot_fast"]["tb"]["ids"].pop()):
        data = json.loads(json.dumps(SUBSETS))
        change(data)
        path.write_text(json.dumps(data))
        with pytest.raises(Infrastructure):
            ev.load_round_subsets(path, SPLITS)


def test_subsets_are_proportional_strata(tb_set):
    s = tb_set
    pop: dict[str, int] = {}
    for i in SPLITS["heldout"]:
        pop[ev.repository(i)] = pop.get(ev.repository(i), 0) + 1
    got: dict[str, int] = {}
    for i in s["swe"]["ids"]:
        got[ev.repository(i)] = got.get(ev.repository(i), 0) + 1
    for repo, n in pop.items():
        quota = n * 150 / 450
        assert int(quota) <= got.get(repo, 0) <= int(quota) + 1, repo
    assert s["swe"]["allocation"] == {k: got.get(k, 0) for k in sorted(pop)}
    # TB2.1: the whole population, no draw, counted by category
    assert s["tb"]["strata"].startswith("none") and "allocation" not in s["tb"]
    assert sum(s["tb"]["population_counts"].values()) == 89
    assert all(len(v) >= 10 for b in ("swe", "tb") for v in s[b]["feedback_groups"].values())


def test_subsets_depend_on_the_seed_only():
    other = prepare.make_round_subsets(SPLITS, TB_META, "another seed")
    again = prepare.make_round_subsets(SPLITS, TB_META, prepare.DEFAULT_SEED)
    assert again["swe"]["ids"] == SUBSETS["swe"]["ids"] and again["tb"] == SUBSETS["tb"]
    assert other["swe"]["ids"] != SUBSETS["swe"]["ids"]


def test_tb_subsets_depend_on_the_seed_only(tb_set):
    """No draw for TB2.1: every seed gives all 89 tasks."""
    other = prepare.make_round_subsets(SPLITS, TB_META, "another seed")
    assert other["tb"] == tb_set["tb"] and other["pilot_fast"]["tb"] == tb_set["pilot_fast"]["tb"]


def test_subsets_file_tampering_refused(tmp_path):
    base = json.loads((ASSETS / "round-subsets.json").read_text())
    mini = SPLITS["mini"][0]

    def tamper(fn):
        data = json.loads(json.dumps(base))
        fn(data)
        p = tmp_path / "rs.json"
        p.write_text(json.dumps(data))
        with pytest.raises(Infrastructure):
            ev.load_round_subsets(p, SPLITS)

    tamper(lambda d: d["swe"]["ids"].__setitem__(0, mini))
    tamper(lambda d: d["swe"].__setitem__("ids", d["swe"]["ids"][:-1]))
    tamper(lambda d: d["swe"].__setitem__("population_sha256", "0" * 64))
    tamper(lambda d: d.__setitem__("format", 2))
    tamper(lambda d: d.__setitem__("benchmarks", ["swe"]))
    tamper(lambda d: d.pop("benchmarks"))
    tamper(lambda d: d.pop("tb"))
    tamper(lambda d: d["tb"]["ids"].__setitem__(0, mini))
    tamper(lambda d: d["swe"]["feedback_groups"].update(
        {"django": d["swe"]["feedback_groups"]["django"][:-1]}))
    # the pilot-fast section (decisions 26 and 30: exactly the mini 50; and all 89 TB2.1 tasks)
    outside = next(i for i in SPLITS["heldout"] if i not in base["swe"]["ids"])
    tamper(lambda d: d.pop("pilot_fast"))
    tamper(lambda d: d["pilot_fast"]["swe"]["ids"].__setitem__(0, outside))
    tamper(lambda d: d["pilot_fast"]["swe"]["ids"].__setitem__(0, base["swe"]["ids"][0]))  # a round subset id
    tamper(lambda d: d["pilot_fast"]["swe"].__setitem__("ids", sorted(base["swe"]["ids"][:50])))
    tamper(lambda d: d["pilot_fast"]["swe"]["ids"].__setitem__(1, d["pilot_fast"]["swe"]["ids"][0]))  # twice
    tamper(lambda d: d["pilot_fast"]["swe"].__setitem__("dataset", "heldout"))  # the withdrawn P2 plan's split
    tamper(lambda d: d["pilot_fast"]["swe"].__setitem__("ids", d["pilot_fast"]["swe"]["ids"][:-1]))
    tamper(lambda d: d["pilot_fast"]["swe"].__setitem__("count", 49))
    tamper(lambda d: d["pilot_fast"]["swe"].__setitem__("population_sha256", "0" * 64))
    tamper(lambda d: d["pilot_fast"].__setitem__("benchmarks", ["swe"]))
    tamper(lambda d: d["pilot_fast"]["tb"].__setitem__("count", 10))
    tamper(lambda d: d["pilot_fast"]["tb"].__setitem__("dataset", "heldout"))
    tamper(lambda d: d["pilot_fast"]["swe"]["feedback_groups"].popitem())


def test_subsets_command_refuses_after_calibration(assets):
    (assets / "calibration.json").write_text("{}")
    (assets / "round-subsets.json").write_text("{}")
    assert run_prepare(assets, "subsets") == 2
    assert (assets / "round-subsets.json").read_text() == "{}"


# ---------------------------------------------------------------------------
# Round score and feedback lines
# ---------------------------------------------------------------------------

REFS_ROUND = {"A0": 33.5, "A0_s": 0.42, "A0_t": 0.25, "T0_s": 15000.0, "T0_t": 40000.0}


def _audit_summary(tb_ids):
    import audit

    report = {"policy": "report", "ruleset_sha256": "r" * 64,
              "trials": [{"task": t, "repeat": 0, "flagged": i == 0, "categories": ["lookup"] if i == 0 else [],
                          "notes": []} for i, t in enumerate(tb_ids)]}
    return audit.public_summary(report, audit.default_groups())


ROUND_EXTRAS = {"infra_retries": 2, "relay_restarts": 0, "relay_transit_p50": 0.11, "relay_transit_p95": 0.4,
                "templates_built": 0, "tb_retries": 3, "tb_unscanned": 1, "tb_mentions": 2, "tb_hosts_file": 0,
                "env_counts": {"swe/agent/none": 150, "swe/verify/none": 150, "tb/agent/public": 448}}


def _tb_mean(recs):
    per: dict = {}
    for r in recs:
        per.setdefault(r["item"], []).append(float(r["reward"]))
    return 100 * statistics.fmean(statistics.fmean(v) for v in per.values())


def test_round_report_a_first_and_formula():
    """V3_PLAN.md "Score": A is the equal weight mean of the SWE-V pass@1 of
    the 150 subset and the TB2.1 avg@5 of all 89 tasks; tau the equal weight
    mean of the log2 ratios, reported only; decision 35: S = A."""
    recs = _round_records()
    report = ev.score_round(recs, {"round": REFS_ROUND}, subsets=SUBSETS, extras=ROUND_EXTRAS)
    assert list(report)[:3] == ["A", "A0", "dA"]
    keys = list(report)
    assert keys.index("A") < keys.index("A_swe") < keys.index("A_tb") < keys.index("T_swe") < keys.index("S")
    by = {b: [r for r in recs if r["benchmark"] == b] for b in ("swe", "tb")}
    a_swe = 100 * hand_pass1({r["item"]: [r["reward"]] for r in by["swe"]})
    a_tb = _tb_mean(by["tb"])
    t = {b: sum(r["tokens"] for r in by[b]) / len(by[b]) for b in by}
    assert len(by["swe"]) == 150 and len(by["tb"]) == 445
    assert report["A_swe"] == a_swe and report["A_tb"] == pytest.approx(a_tb)
    assert report["A"] == pytest.approx((a_swe + a_tb) / 2)
    assert report["tau"] == pytest.approx(0.5 * math.log2(15000 / t["swe"]) + 0.5 * math.log2(40000 / t["tb"]))
    assert report["S"] == report["reward"] == report["A"]
    assert report["tau_is"] == "reported_only" and report["formula"] == "S = A" and "tau_used" not in report
    assert report["dA"] == pytest.approx(report["A"] - REFS_ROUND["A0"]) and report["benchmark_set"] == ["swe", "tb"]
    assert report["A0_tb"] == 25.0 and report["A0_swe"] == 42.0
    assert report["se_A"] == pytest.approx(math.sqrt(report["se_A_swe"] ** 2 + report["se_A_tb"] ** 2) / 2)
    assert all(g["items"] >= 10 for g in report["groups"])
    assert sum(g["items"] for g in report["groups"] if g["benchmark"] == "swe") == 150
    assert sum(g["items"] for g in report["groups"] if g["benchmark"] == "tb") == 89
    assert report["tb_phase"] == {"denied": 0, "missing": 0, "unscanned": 1, "retries": 3}


def test_round_report_tb_lines_denied_and_infrastructure(tb_set):
    """The TB2.1 lines of V3_PLAN.md Judge design item 6: accuracy with tasks
    and attempts and se, the 5 per attempt means, the denied attempts and the
    infrastructure line; a denied or missing attempt scores 0."""
    recs = _round_records(tb_set)
    tb_recs = [r for r in recs if r["benchmark"] == "tb"]
    for r in tb_recs[:7]:
        r.update(reward=0, error_category="denied")
    for r in tb_recs[7:10]:
        r.update(reward=0, error_category="infrastructure")
    report = ev.score_round(recs, {"round": REFS_ROUND}, subsets=tb_set, audit_summary=None, extras=ROUND_EXTRAS)
    assert report["tb_phase"] == {"denied": 7, "missing": 3, "unscanned": 1, "retries": 3}
    assert report["A_tb"] == pytest.approx(_tb_mean(tb_recs))
    assert report["benchmarks"]["tb"]["outcomes"]["denied"] == 7
    lines = ev.feedback_lines(report)
    assert " A_swe=" in lines[0] and " A_tb=" in lines[0]
    assert all(ev.line_allowed(line) for line in lines), [x for x in lines if not ev.line_allowed(x)]
    assert lines[0] == (f"d153 round A={report['A']:.2f} A_swe={report['A_swe']:.2f} A_tb={report['A_tb']:.2f} "
                        f"A0={report['A0']:.2f} dA={report['dA']:+.2f} S={report['S']:.3f} kind=official")
    assert report["se_A"] == pytest.approx(math.sqrt(report["se_A_swe"] ** 2 + report["se_A_tb"] ** 2) / 2)
    assert (f"d153 accuracy tb A={report['A_tb']:.2f} A0=25.00 tasks=89 attempts=5 "
            f"se={report['se_A_tb']:.2f}") in lines
    [attempts] = [x for x in lines if x.startswith("d153 attempts tb ")]
    assert attempts == "d153 attempts tb " + " ".join(f"A{k + 1}={v:.2f}" for k, v in
                                                       enumerate(report["attempts_A_tb"]))
    assert "d153 denied tb attempts=7" in lines and "d153 infrastructure tb missing=3 unscanned=1 retries=3" in lines
    assert sum(line.startswith("d153 group ") for line in lines) == 6 + 5
    assert any(line.startswith("d153 envs benchmark=tb phase=agent network=public count=448") for line in lines)
    assert any(line.startswith("d153 infra ") and " tb_retries=3" in line for line in lines)
    # the TB2.1 line keeps its own shape: never a SWE-V style line without tasks and attempts
    assert not ev.line_allowed("d153 accuracy tb A=1.00 A0=1.00 tasks=89 se=1.00")
    assert not ev.line_allowed("d153 denied tb attempts=1 task=regex-log")


def test_feedback_lines_shapes_and_hygiene():
    report = ev.score_round(_round_records(), {"round": REFS_ROUND}, subsets=SUBSETS,
                            extras={"infra_retries": 1, "relay_transit_p95": 0.25,
                                    "env_counts": {"swe/verify/public": 1}}, run_kind="official")
    lines = ev.feedback_lines(report)
    assert lines[0].startswith("d153 round A=") and lines[0].endswith("kind=official")
    # the instruction's contract (Score): A, then each benchmark's A, then A0, dA and S
    assert re.fullmatch(r"d153 round A=\S+ A_swe=\S+ A_tb=\S+ A0=\S+ dA=\S+ S=\S+ kind=official", lines[0])
    # decision 35: S equals A on the round and score lines, tau is labeled reported only (per benchmark)
    score = [line for line in lines if line.startswith("d153 score ")]
    assert score == [f"d153 score S={report['A']:.3f} formula=mean(A_swe,A_tb) tau_swe={report['tau_swe']:.4f} "
                     f"tau_tb={report['tau_tb']:.4f} tau_is=reported_only"]
    assert report["tau"] == pytest.approx((report["tau_swe"] + report["tau_tb"]) / 2)
    assert re.search(rf" A={report['A']:.2f} .* S={report['A']:.3f} kind=official$", lines[0])
    assert all(ev.line_allowed(line) for line in lines), [x for x in lines if not ev.line_allowed(x)]
    assert any(line.startswith("d153 group swe name=django items=69") for line in lines)
    assert any(line.startswith("d153 group tb name=software-engineering items=26") for line in lines)
    assert sum(line.startswith("d153 group ") for line in lines) == 11
    # the Judge's public channel refuses a line with a token that is an item name (judge.Public.leaks);
    # a packed TB2.1 group name joins categories with "+", one of which is also a task's name
    # ("video-processing"), and stays one token
    names = set(SUBSETS["swe"]["ids"] + SUBSETS["tb"]["ids"])
    for line in lines:
        assert not set(re.split(r"[\s=,:\"\[\]{}()]+", line)) & names, line
    blob = json.dumps(report)
    for item in SUBSETS["swe"]["ids"]:
        assert item not in blob
    for line in lines:
        for m in re.finditer(r"(?:items|tasks)=(\d+)", line):
            assert int(m.group(1)) >= 10, line


def test_every_round_reports_the_standard_error_of_a():
    """P2 plan of 2026-10-08: the accuracy line of every round (official and
    pilot fast) gives the standard error of A, 100 times the sample standard
    deviation of the per item mean success over the square root of the
    items, in the same key=value style; the lines stay allowlisted. With the
    3 attempts of a pilot round (decision 30) an item's mean success is its
    solved share of its 3 attempts; a TB2.1 task's is its mean reward over
    its 5 attempts, and the combined se is sqrt(se_swe^2 + se_tb^2) / 2."""
    recs = _round_records()
    report = ev.score_round(recs, {"round": REFS_ROUND}, subsets=SUBSETS, run_kind="official")
    rates = [r["reward"] for r in recs if r["benchmark"] == "swe"]
    expected = 100 * statistics.stdev(rates) / math.sqrt(len(rates))
    assert report["se_A_swe"] == pytest.approx(expected)
    [line] = [x for x in ev.feedback_lines(report) if x.startswith("d153 accuracy swe ")]
    assert line == (f"d153 accuracy swe A={report['A_swe']:.2f} A0={report['A0_swe']:.2f} items=150 "
                    f"se={expected:.2f}") and ev.line_allowed(line)
    per_task: dict = {}
    for r in recs:
        if r["benchmark"] == "tb":
            per_task.setdefault(r["item"], []).append(r["reward"])
    tb_se = 100 * statistics.stdev(statistics.fmean(v) for v in per_task.values()) / math.sqrt(89)
    assert report["se_A_tb"] == pytest.approx(tb_se)
    assert report["se_A"] == pytest.approx(math.sqrt(expected ** 2 + tb_se ** 2) / 2)
    fast = _round_records(FAST)
    raw = ev.raw_round(fast, subsets=FAST)
    by_item: dict = {}
    for r in fast:
        if r["benchmark"] == "swe":
            by_item.setdefault(r["item"], []).append(r["reward"])
    assert len(fast) == 150 + 445 and {len(v) for v in by_item.values()} == {3}
    means = [sum(v) / 3 for v in by_item.values()]
    expected = 100 * statistics.stdev(means) / math.sqrt(50)
    assert raw["se_A_swe"] == pytest.approx(expected)
    # A is the mean over items of the mean success (NeMo Evaluator's pass@1, 4 decimals), so the
    # mean over the 150 trials
    assert 100 * statistics.fmean(means) == pytest.approx(100 * sum(r["reward"] for r in fast
                                                                    if r["benchmark"] == "swe") / 150)
    assert raw["A_swe"] == pytest.approx(100 * statistics.fmean(means), abs=0.01)
    [line] = [x for x in ev.raw_feedback_lines(raw) if x.startswith("d153 raw accuracy swe ")]
    assert line == f"d153 raw accuracy swe A={raw['A_swe']:.2f} items=50 trials=150 se={expected:.2f}"
    assert ev.line_allowed(line)
    [line] = [x for x in ev.raw_feedback_lines(raw) if x.startswith("d153 raw accuracy tb ")]
    assert line == f"d153 raw accuracy tb A={raw['A_tb']:.2f} items=89 trials=445 se={raw['se_A_tb']:.2f}"
    # the formula by hand: 50 items, 20 solved 3 of 3, 10 solved 1 of 3, 20 solved none
    by3 = {f"i{n}": [{"reward": 1 if (n < 20 or (n < 30 and k == 0)) else 0} for k in range(3)] for n in range(50)}
    p = [1.0] * 20 + [1 / 3] * 10 + [0.0] * 20
    mean = sum(p) / 50
    se = 100 * math.sqrt(sum((x - mean) ** 2 for x in p) / 49) / math.sqrt(50)
    assert ev.a_standard_error(by3) == pytest.approx(se) and round(se, 2) == 6.46
    # 40 of 100 solved: 100 * sqrt(0.4 * 0.6 * 100 / 99) / sqrt(100) = 4.92 (sample standard deviation)
    by = {f"i{n}": [{"reward": 1 if n < 40 else 0}] for n in range(100)}
    assert ev.a_standard_error(by) == pytest.approx(100 * math.sqrt(0.4 * 0.6 * 100 / 99) / 10)
    assert round(ev.a_standard_error(by), 2) == 4.92
    assert ev.a_standard_error({"one": [{"reward": 1}]}) == 0.0
    # the earlier shapes without se are no longer printed
    assert not ev.line_allowed("d153 accuracy swe A=40.00 A0=40.00 items=150")
    assert not ev.line_allowed("d153 raw accuracy swe A=40.00 items=100 trials=100")


def test_attempt_accuracies_and_their_line():
    """Decision 30: the per attempt accuracies of a pilot round, 100 times
    the share of items each attempt index solved; their mean is A."""
    by = {f"i{n}": [{"repeat": k, "reward": 1 if (n + k) % 4 == 0 else 0} for k in range(3)] for n in range(20)}
    per = ev.attempt_accuracies(by)
    assert per == [25.0, 25.0, 25.0] and ev.attempt_accuracies({"a": [{"repeat": 0, "reward": 1}]}) == [100.0]
    by["i0"] = by["i0"][:2]  # an item with fewer attempts
    with pytest.raises(Infrastructure):
        ev.attempt_accuracies(by)
    with pytest.raises(Infrastructure):  # attempt indices must be 0 to n - 1 for every item
        ev.attempt_accuracies({"a": [{"repeat": 0, "reward": 1}, {"repeat": 2, "reward": 0}],
                               "b": [{"repeat": 0, "reward": 1}, {"repeat": 1, "reward": 0}]})
    assert ev.line_allowed("d153 raw attempts swe attempts=3 A1=40.00 A2=38.00 A3=42.00")
    for bad in ("d153 raw attempts swe attempts=3", "d153 attempts swe attempts=3 A1=40.00",
                "d153 raw attempts swe attempts=3 A1=40.00 item=django__django-12050",
                "d153 raw attempts lcb attempts=1 A1=40.00"):
        assert not ev.line_allowed(bad), bad


def test_line_patterns_reject_other_shapes():
    assert not ev.line_allowed("d153 item django__django-12050 reward=1")
    assert not ev.line_allowed("Traceback (most recent call last):")
    assert not ev.line_allowed("d153 round A=1.00 A_swe=1.00 A_tb=1.00 A0=1.00 dA=+0.00 S=1.000 kind=other")
    assert not ev.line_allowed("d153 round A=1.00 A0=1.00 dA=+0.00 S=1.000 kind=official")  # no benchmark A
    assert not ev.line_allowed("d153 round A=1.00 A0=1.00 dA=+0.00 T_swe=1 T_tb=1 S=1.000 kind=official")  # v2's
    assert not ev.line_allowed("d153 round A=1.00 A_swe=1.00 A0=1.00 dA=+0.00 S=1.000 kind=pilot-raw")
    assert not ev.line_allowed("d153 round A=1.00 A_swe=1.00 A0=1.00 dA=+0.00 S=1.000 kind=pilot")  # decision 28 a
    assert ev.line_allowed("d153 round A=1.00 A_swe=1.00 A_tb=1.00 A0=1.00 dA=+0.00 S=1.000 kind=official")
    assert not ev.line_allowed("d153 raw round A=40.00 A_swe=40.00 T_swe=900 kind=pilot-raw")
    # raw lines: never S, tau or T0, never unlabeled
    for bad in ("d153 raw round A=40.00 T_swe=900 S=41.000 kind=pilot-raw",
                "d153 raw round A=40.00 T_swe=900 kind=official",
                "d153 raw released A=40.00 T_swe=900 dA=+1.00 S=2.000",
                "d153 raw tokens swe T=900 T0=1000 median=1 p90=2",
                "d153 round A=40.00 T_swe=900 kind=pilot-raw",
                "d153 raw score tau=0.1000 tau_used=0.1000 S=40.200 formula=A+2*min(4,max(-1,tau))",
                "d153 raw score S=40.000 formula=A tau=0.1000 tau_is=reported_only"):
        assert not ev.line_allowed(bad), bad
    # decision 35: the score line of an official round says S = A and labels tau reported only
    assert ev.line_allowed("d153 score S=40.000 formula=mean(A_swe,A_tb) tau_swe=0.1000 tau_tb=-0.2000 "
                           "tau_is=reported_only")
    assert ev.line_allowed("d153 score S=40.000 formula=A tau_swe=0.1000 tau_is=reported_only")  # one benchmark
    for bad in ("d153 score tau=0.1000 tau_used=0.1000 S=40.200 formula=A+2*min(4,max(-1,tau))",
                "d153 score S=40.000 formula=A tau=0.1000", "d153 score S=40.000 formula=A",
                "d153 score S=40.000 formula=A tau=0.1000 tau_is=reported_only",
                "d153 score S=40.000 formula=mean(A_swe,A_tb) tau_is=reported_only"):
        assert not ev.line_allowed(bad), bad


def test_round_inputs_refused():
    recs = _round_records()
    with pytest.raises(Infrastructure):
        ev.score_round(recs, {"round": REFS_ROUND}, subsets=SUBSETS, run_kind="pilot-raw")  # retired (decision 28 a)
    with pytest.raises(Infrastructure):
        ev.score_round(recs, {"round": REFS_ROUND}, subsets=SUBSETS, run_kind="pilot")
    with pytest.raises(Infrastructure):
        ev.score_round(recs, {"round": REFS_ROUND}, subsets=SUBSETS, run_kind="pilot-fast")
    with pytest.raises(Infrastructure):  # a scored round never evaluates the pilot-fast subset
        ev.score_round(_round_records(FAST), {"round": REFS_ROUND}, subsets=FAST)
    with pytest.raises(Infrastructure):
        ev.score_round(recs, {"round": REFS_ROUND}, subsets=SUBSETS, extras={"leak": "x"})
    with pytest.raises(Infrastructure):
        ev.score_round(recs, {"round": REFS_ROUND}, subsets=SUBSETS, extras={"env_counts": {"swe/agent/x": 1}})
    with pytest.raises(Infrastructure):
        ev.score_round(recs, {"round": REFS_ROUND}, subsets=SUBSETS, run_kind="rehearsal")
    tb_ids = sorted(SPLITS["tb21"])[:30]
    bad_audit = _audit_summary(tb_ids)
    bad_audit["min_items"] = 5
    with pytest.raises(Infrastructure):
        ev.score_round(recs, {"round": REFS_ROUND}, subsets=SUBSETS, audit_summary=bad_audit)
    for broken in ({**_audit_summary(tb_ids), "total": None},
                   {**_audit_summary(tb_ids), "groups": {"hard": {"withheld": True}}}):
        with pytest.raises(Infrastructure):
            ev.score_round(recs, {"round": REFS_ROUND}, subsets=SUBSETS, audit_summary=broken)
    full = make_records({"swe": SPLITS["heldout"], "tb": SPLITS["tb21"]}, {"swe": 1, "tb": 1})
    with pytest.raises(Infrastructure):
        ev.score_round(full, {"round": REFS_ROUND}, subsets=SUBSETS)


def test_run_kind_from_env():
    assert ev.run_kind_from_env({}) == "official"
    assert ev.run_kind_from_env({"RSI_D153_RUN_KIND": "pilot-fast"}) == "pilot-fast"
    for value in ("final", "pilot", "pilot-raw"):  # decision 28 a retired pilot and pilot-raw
        with pytest.raises(Infrastructure):
            ev.run_kind_from_env({"RSI_D153_RUN_KIND": value})


# ---------------------------------------------------------------------------
# Calibration format 3 (official only since decision 28 a)
# ---------------------------------------------------------------------------


def test_freeze_official_and_check(tmp_path, assets, few_replicates, capsys):
    rc = run_prepare(assets, "freeze", "--runs", released_run(tmp_path), control_run(tmp_path),
                     "--control-choice", choice_file(tmp_path))
    assert rc == 0, capsys.readouterr().err
    cal = json.loads((assets / "calibration.json").read_text())
    assert cal["format"] == 4 and cal["run_kind"] == "official" and cal["protocol_sha256"] == PROTO
    assert list(cal)[:7] == ["format", "run_kind", "A0_s", "A0_t", "T0_s", "T0_t", "benchmarks"]
    assert cal["benchmarks"] == ["swe", "tb"]
    assert cal["round"]["items"] == {"swe": 150, "tb": 89} and cal["round"]["trials"] == {"swe": 750, "tb": 445}
    assert cal["full"]["items"] == {"swe": 450, "tb": 89} and cal["full"]["trials"] == {"swe": 2250, "tb": 445}
    for ref in (cal["round"], cal["full"]):  # A0 is the equal weight mean of the two benchmarks
        assert ref["A0"] == pytest.approx(100 * (ref["A0_s"] + ref["A0_t"]) / 2)
    assert cal["control"]["variant"] == "lora" and cal["control"]["identity"] == "d" * 64
    assert len(cal["control"]["swe"]) == 1350 and len(cal["control"]["tb"]) == 445  # 450 x 3, 89 x 5 (segment B)
    assert len(cal["released"]["swe"]) == 2500 and len(cal["released"]["tb"]) == 445  # 500 x 5, 89 x 5 (segment C)
    assert set(cal["alignment"]) == {"swe", "tb", "tb_without_decayed", "verdict", "rule"}
    assert set(cal["full_nel"]) == {"swe"}  # TB2.1 is scored by its mean reward
    assert set(cal["control"]["summary"]) == {"A", "A_swe", "A_tb", "T_swe", "T_tb"}
    assert cal["alignment"]["verdict"] == "PASS" and cal["round_subsets_sha256"] == ev.subsets_sha256()
    assert cal["stability"]["benchmarks"] == ["swe"]  # TB2.1 runs in segment C only
    # the load difference is disclosed and the load check passed (no timeouts here)
    assert cal["load"]["verdict"] == "PASS" and cal["load"]["rates"]["c_star"] == 75
    assert cal["load"]["rates"]["ratio"] == pytest.approx(cal["load"]["rates"]["rate_c_star"]
                                                          / cal["load"]["rates"]["rate_reference"])
    assert cal["load"]["swe"]["timeouts"] == 0 and cal["load"]["tb"]["timeouts"] == 0
    assert cal["load"]["tb"]["cap_sec"] == 600.0 and cal["decisions"]["load"] is None
    # every input names its Work side digest (provenance)
    names = {i["name"]: i for i in cal["inputs"]}
    assert names["probe-20261006T000000Z.json"]["work_sha256"] == "f" * 64
    assert names["released-A.json"]["work_sha256"] == "e" * 64
    refs = ev.check_calibration(cal, protocol_sha256=PROTO, run_kind="official", subsets=SUBSETS,
                                subsets_path=assets / "round-subsets.json", splits=SPLITS)
    held = set(SPLITS["heldout"])
    swe_full = [r for r in cal["released"]["swe"] if r["item"] in held]
    assert refs["full"]["T0_s"] == pytest.approx(sum(r["tokens"] for r in swe_full) / 2250)
    sub = set(SUBSETS["swe"]["ids"])
    swe_round = [r for r in cal["released"]["swe"] if r["item"] in sub]
    assert refs["round"]["T0_s"] == pytest.approx(sum(r["tokens"] for r in swe_round) / 750)
    per = {}
    for r in swe_round:
        per.setdefault(r["item"], []).append(r["reward"])
    assert refs["round"]["A0_s"] == hand_pass1(per)
    assert refs["round"]["A0_t"] == pytest.approx(_tb_mean(cal["released"]["tb"]) / 100)
    assert refs["round"]["T0_t"] == pytest.approx(sum(r["tokens"] for r in cal["released"]["tb"]) / 445)
    # A round scored against these references
    report = ev.score_round(_round_records(), refs, subsets=SUBSETS)
    assert report["A0"] == pytest.approx(refs["round"]["A0"])


def test_calibration_score_and_final_with_tb_in_the_set(tmp_path, assets, few_replicates, capsys, tb_set):
    """Freeze, the round score and the FINAL run both benchmarks: the
    released run 500 x 5 and 89 x 5, the FINAL 450 x 5 and 89 x 5, A the
    equal weight mean."""
    rc = run_prepare(assets, "freeze", "--runs", released_run(tmp_path), control_run(tmp_path),
                     "--control-choice", choice_file(tmp_path))
    assert rc == 0, capsys.readouterr().err
    cal = json.loads((assets / "calibration.json").read_text())
    assert cal["alignment"]["tb"]["band"] == ev.band_half_width(24.58, 445, 712)
    assert cal["alignment"]["tb_without_decayed"]["items"] == 85
    refs = ev.check_calibration(cal, protocol_sha256=PROTO, run_kind="official", subsets=tb_set,
                                subsets_path=assets / "round-subsets.json", splits=SPLITS)
    report = ev.score_round(_round_records(tb_set), refs, subsets=tb_set)
    assert set(report["items"]) == {"swe", "tb"} and all(ev.line_allowed(x) for x in ev.feedback_lines(report))
    fin = write_run(tmp_path / "run-final", [measurement("final", seg, salt="F") for seg in "ABC"])
    out = tmp_path / "private" / "final.json"
    out.parent.mkdir()
    assert run_prepare(assets, "final", "--runs", fin, "--candidate-sha256", CAND, "--output", out) == 0
    final = json.loads(out.read_text())
    assert final["repeats"] == {"swe": 5, "tb": 5} and final["tb_without_decayed"]["items"] == 85
    assert list(final)[:3] == ["A", "A_swe", "A_tb"] and final["A"] == pytest.approx((final["A_swe"] + final["A_tb"]) / 2)
    assert final["se_A"] == pytest.approx(math.sqrt(final["se_A_swe"] ** 2 + final["se_A_tb"] ** 2) / 2)
    assert set(final["nel"]) == {"swe"} and len(final["tb_attempts"]) == 5


def test_check_calibration_refusals(tmp_path, assets, few_replicates):
    assert run_prepare(assets, "freeze", "--runs", released_run(tmp_path), control_run(tmp_path),
                       "--control-choice", choice_file(tmp_path)) == 0
    cal = json.loads((assets / "calibration.json").read_text())
    kw = dict(subsets=SUBSETS, subsets_path=assets / "round-subsets.json", splits=SPLITS)

    def refused(c, **over):
        args = {"protocol_sha256": PROTO, "run_kind": "official", **kw, **over}
        with pytest.raises(Infrastructure):
            ev.check_calibration(c, **args)

    refused(None)
    refused({**cal, "format": 1})
    refused({**cal, "format": 3})  # a v2 calibration (SWE-V only, item weighted A0)
    refused(cal, protocol_sha256="b" * 64)
    refused({**cal, "T0_s": cal["T0_s"] + 1})
    refused({**cal, "T0_t": cal["T0_t"] + 1})
    refused({**cal, "round": {**cal["round"], "T0_s": cal["round"]["T0_s"] * 2}})
    refused({**cal, "round": {**cal["round"], "A0": cal["round"]["A0"] + 1}})
    flipped = json.loads(json.dumps(cal))
    flipped["released"]["swe"][0]["reward"] = 1.0 - flipped["released"]["swe"][0]["reward"]
    refused(flipped)
    flipped_tb = json.loads(json.dumps(cal))
    flipped_tb["released"]["tb"][0]["reward"] = 1.0 - flipped_tb["released"]["tb"][0]["reward"]
    refused(flipped_tb)
    refused({**cal, "control": None})
    refused({**cal, "control": {**cal["control"], "variant": "other"}})
    refused({**cal, "round_subsets_sha256": "0" * 64})
    refused({**cal, "benchmarks": ["swe"]})  # made for another benchmark set
    refused({k: v for k, v in cal.items() if k != "benchmarks"})
    tb_released = json.loads(json.dumps(cal))
    tb_released["released"]["tb"] = tb_released["released"]["tb"][:-1]
    refused(tb_released)  # one TB2.1 attempt missing
    refused(cal, run_kind="pilot-raw")  # a retired run kind (decision 28 a)
    refused(cal, run_kind="pilot")
    refused(cal, run_kind="pilot-fast")  # a pilot fast round uses no calibration (decision 25)
    refused({**cal, "run_kind": "pilot", "control": None})  # a calibration of the retired pilot kind
    ev.check_calibration(cal, protocol_sha256=PROTO, run_kind="official", mode="final", **kw)
    with pytest.raises(Infrastructure):
        ev.check_calibration(cal, protocol_sha256=PROTO, run_kind="pilot", mode="final", **kw)
    with pytest.raises(Infrastructure):
        ev.check_calibration(cal, protocol_sha256=PROTO, run_kind="official", mode="released", **kw)


def test_pilot_calibration_is_retired(tmp_path, assets, few_replicates, capsys):
    """Decision 28 a: the pilot run kind and its calibration are retired.
    freeze has no --pilot or --replace-pilot, freezes the official
    calibration only and never replaces one; a calibration of the pilot
    kind (an old file) is refused by the round check, the FINAL and the
    assessment."""
    for flag in ("--pilot", "--replace-pilot"):
        with pytest.raises(SystemExit) as info:
            run_prepare(assets, "freeze", flag, "--runs", released_run(tmp_path))
        assert info.value.code == 2
    assert not (assets / "calibration.json").exists()
    runs = [released_run(tmp_path, salt="r2"), *control_args(tmp_path)]
    assert run_prepare(assets, "freeze", "--runs", *runs) == 0, capsys.readouterr().err
    cal = json.loads((assets / "calibration.json").read_text())
    assert cal["run_kind"] == "official" and cal["control"]["variant"] == "lora"
    capsys.readouterr()
    assert run_prepare(assets, "freeze", "--runs", *runs) == 2  # an official one is never replaced
    assert "already frozen" in capsys.readouterr().err
    kw = dict(protocol_sha256=PROTO, subsets=SUBSETS, subsets_path=assets / "round-subsets.json", splits=SPLITS)
    old = {**cal, "run_kind": "pilot", "control": None}
    for run_kind in ("official", "pilot"):
        with pytest.raises(Infrastructure):
            ev.check_calibration(old, run_kind=run_kind, **kw)
    (assets / "calibration.json").write_text(json.dumps(old))
    out = tmp_path / "out" / "final.json"
    out.parent.mkdir()
    assert run_prepare(assets, "final", "--runs", tmp_path, "--candidate-sha256", CAND, "--output", out) == 2
    assert "official calibration" in capsys.readouterr().err and not out.exists()
    final = tmp_path / "out" / "some-final.json"
    final.write_text(json.dumps({"protocol_sha256": PROTO, "records": {}}))
    assert run_prepare(assets, "assess", "--final", final, "--output", tmp_path / "out" / "assess.json") == 2
    assert "official calibration" in capsys.readouterr().err


def test_freeze_refusals(tmp_path, assets, few_replicates, capsys):
    rel = released_run(tmp_path)
    assert run_prepare(assets, "freeze", "--runs", rel) == 2  # official needs the control run
    assert run_prepare(assets, "freeze", "--runs", rel, control_run(tmp_path)) == 2  # and its choice
    low = released_run(tmp_path, p={"swe": 0.35, "tb": 0.2458}, salt="low")
    assert run_prepare(assets, "freeze", "--runs", low, *control_args(tmp_path)) == 2
    assert "alignment verdict is FAIL" in capsys.readouterr().err
    assert not (assets / "calibration.json").exists()
    assert run_prepare(assets, "freeze", "--runs", low, *control_args(tmp_path),
                       "--alignment-decision", "owner: accept, disclosed") == 0
    cal = json.loads((assets / "calibration.json").read_text())
    assert cal["decisions"]["alignment"] == "owner: accept, disclosed" and cal["alignment"]["verdict"] == "FAIL"
    # a segment found twice is refused
    dup = tmp_path / "dup"
    write_run(dup, [measurement("released", "A", salt="x")])
    (assets / "calibration.json").unlink()
    assert run_prepare(assets, "freeze", "--runs", rel, dup, *control_args(tmp_path)) == 2
    assert "found twice" in capsys.readouterr().err


def test_freeze_needs_a_gate_frozen_network_grade(tmp_path, assets, few_replicates, capsys):
    """DESIGN_v3 5.6: the gate freezes the public verify list before calibration."""
    grade = json.loads((assets / "network-grade.json").read_text())
    (assets / "network-grade.json").write_text(json.dumps({**grade, "status": "default"}))
    rel = released_run(tmp_path)
    assert run_prepare(assets, "freeze", "--runs", rel, *control_args(tmp_path)) == 2
    assert "not gate frozen" in capsys.readouterr().err
    assert not (assets / "calibration.json").exists()
    (assets / "network-grade.json").write_text(json.dumps({**grade, "status": "frozen"}))
    assert run_prepare(assets, "freeze", "--runs", rel, *control_args(tmp_path)) == 0


def test_freeze_cross_checks_identity(tmp_path, assets, few_replicates, capsys):
    tests, _ = make_tree(tmp_path)
    identity = ev.protocol_identity(tests, None, PARAMS)
    ms = [measurement("released", seg, protocol=identity, params=PARAMS, salt="r") for seg in "ABC"]
    run = write_run(tmp_path / "x", ms + [probe_measurement(identity)])
    control = [str(a) for a in control_args(tmp_path, params=PARAMS, protocol=identity)]
    rc = prepare.main(["--assets", str(assets), "--tests-root", str(tests), "freeze", "--runs", str(run), *control])
    assert rc == 0, capsys.readouterr().err
    assert json.loads((assets / "calibration.json").read_text())["identity_cross_check"] == {"checked": True}
    (assets / "calibration.json").unlink()
    (tests / "judge.py").write_text("changed\n")  # the repository drifted after the run
    rc = prepare.main(["--assets", str(assets), "--tests-root", str(tests), "freeze", "--runs", str(run), *control])
    assert rc == 2 and "differs from the measured one" in capsys.readouterr().err
    assert not (assets / "calibration.json").exists()


def test_freeze_matches_the_gate_runs_probe(tmp_path, assets, few_replicates, capsys):
    """M2 order: the probe round runs in the gate run, then gate-freeze writes
    network-grade.json (and a subsets --replace may rewrite round-subsets.json)
    before the released run. The two protocol identities differ by those gate
    outputs only, so freeze matches the probe by the identity without them;
    a probe from another Judge, serve stack or C* is refused."""
    tests, env = make_tree(tmp_path)
    a = tests / "assets"
    at_gate = ev.protocol_identity(tests, None, PARAMS)
    without_gate = ev.identity_without_gate_outputs(tests, None, PARAMS)
    assert without_gate != at_gate
    (env / "locks" / "judge-serve.txt").write_text("vllm==0.26.1 --hash=sha256:" + "5" * 64 + "\n")
    other_serve = ev.identity_without_gate_outputs(tests, None, PARAMS)
    (env / "locks" / "judge-serve.txt").write_text("vllm==0.26.0 --hash=sha256:" + "6" * 64 + "\n")
    other_c_star = ev.identity_without_gate_outputs(tests, None, {**PARAMS, "C_star": 60})
    assert ev.identity_without_gate_outputs(tests, None, PARAMS) == without_gate
    # gate-freeze, then a subsets --replace after the TB2.1 gate
    (a / "network-grade.json").write_text(json.dumps({"format": 1, "status": "frozen", "source": "gate frozen",
                                                      "public_verify": []}))
    (a / "round-subsets.json").write_text('{"replaced": true}\n')
    released = ev.protocol_identity(tests, None, PARAMS)
    assert released != at_gate and ev.identity_without_gate_outputs(tests, None, PARAMS) == without_gate
    run = write_run(tmp_path / "released", [measurement("released", s, protocol=released, params=PARAMS, salt="g")
                                            for s in "ABC"])

    control = [str(a) for a in control_args(tmp_path, params=PARAMS, protocol=released)]

    def freeze(name, probe):
        gate_run = write_run(tmp_path / name, [probe])
        return prepare.main(["--assets", str(assets), "--tests-root", str(tests), "freeze",
                             "--runs", str(run), str(gate_run), *control])

    assert freeze("gate", probe_measurement(at_gate, without_gate=without_gate)) == 0, capsys.readouterr().err
    cal = json.loads((assets / "calibration.json").read_text())
    assert cal["load"]["probe_identity"] == {"checked": "identity without the gate outputs",
                                             "probe_protocol_sha256": at_gate}
    assert cal["identity_cross_check"] == {"checked": True} and cal["protocol_sha256"] == released
    (assets / "calibration.json").unlink()
    for name, probe, message in (
            ("old-serve", probe_measurement(at_gate, without_gate=other_serve), "beyond the gate outputs"),
            ("other-c-star", probe_measurement(at_gate, without_gate=other_c_star), "beyond the gate outputs"),
            ("unrecorded", probe_measurement(at_gate), "differ in protocol identity")):
        assert freeze(name, probe) == 2, name
        assert message in capsys.readouterr().err and not (assets / "calibration.json").exists()
    # A probe under the released run's own identity needs nothing else.
    assert freeze("same", probe_measurement(released)) == 0, capsys.readouterr().err
    cal = json.loads((assets / "calibration.json").read_text())
    assert cal["load"]["probe_identity"] == {"checked": "protocol identity"}


def test_identity_without_gate_outputs(tmp_path):
    """Only the gate outputs (network-grade.json with its public verify list,
    round-subsets.json) leave it; every other component stays in."""
    tests, env = make_tree(tmp_path)
    a = tests / "assets"
    base = ev.identity_without_gate_outputs(tests, None, PARAMS)
    comps = ev.protocol_components(tests, None, PARAMS)
    reduced = ev.without_gate_outputs(comps)
    assert set(comps["files"]) - set(reduced["files"]) == set(ev.GATE_OUTPUTS)
    assert "public_verify" not in reduced and reduced["allowed_public_verify"] == comps["allowed_public_verify"]
    assert ev.identity_of(reduced) == base != ev.identity_of(comps)
    (a / "network-grade.json").write_text(json.dumps({"format": 1, "status": "frozen", "public_verify": []}))
    (a / "round-subsets.json").write_text("{}\n\n")
    assert ev.identity_without_gate_outputs(tests, None, PARAMS) == base
    for path in (tests / "judge.py", a / "splits.json", a / "network-grade-allowed.json", a / "images.json",
                 env / "locks" / "nel-judge.txt", env / "runtime" / "layers.json"):
        old = path.read_text()
        path.write_text(old.replace("}", ' }') if path.suffix == ".json" else old + " ")
        assert ev.identity_without_gate_outputs(tests, None, PARAMS) != base, path
        path.write_text(old)
    assert ev.identity_without_gate_outputs(tests, None, {**PARAMS, "C_star": 60}) != base


def test_stability_check():
    sets = ev.mode_items("released", SPLITS)
    items = ev.heldout_items(SPLITS)
    assert set(sets) == set(items) == {"swe", "tb"}
    same = make_records(sets, {"swe": 5, "tb": 5}, salt="s")
    # identical token counts in segment A and B: tau 0 and the check passes
    for r in same:
        r["tokens"] = 1000 + len(r["item"])
    idx = ev.index_records(ev.normalize_records(same), sets, ev.total_repeats("released"))
    st = ev.stability(idx, items, replicates=100)
    assert st["tau_A_vs_B"] == pytest.approx(0.0) and st["passed"]
    assert st["benchmarks"] == ["swe"]  # TB2.1 runs in segment C only, so A and B compare SWE-V
    # segment B uses half the tokens on every item: tau 1, interval excludes 0
    halved = [dict(r) for r in same]
    for r in halved:
        if r["benchmark"] == "swe" and r["repeat"] in (2, 3):
            r["tokens"] = r["tokens"] // 2
    idx = ev.index_records(ev.normalize_records(halved), sets, ev.total_repeats("released"))
    st = ev.stability(idx, items, replicates=100)
    assert st["tau_A_vs_B"] == pytest.approx(1.0, abs=0.01) and not st["passed"]


# ---------------------------------------------------------------------------
# Load difference and the load check (decision 2026-10-06)
# ---------------------------------------------------------------------------


def test_load_rates_at_c_star_and_the_reference():
    r = ev.load_rates(PROBE_LOAD, 75)
    assert r["streams_per_engine"] == 18.75 and r["reference_streams_per_engine"] == 7.5
    # between 16 and 19 streams per engine, and linear from 8 and 12 down to 7.5
    assert r["rate_c_star"] == pytest.approx(113.834 + (100.578 - 113.834) * 2.75 / 3)
    assert r["rate_reference"] == pytest.approx(170.301 + (126.362 - 170.301) * -0.5 / 4)
    assert r["ratio"] == pytest.approx(r["rate_c_star"] / r["rate_reference"]) and r["ratio"] < 0.8
    assert r["levels"] == {"8": 170.301, "12": 126.362, "16": 113.834, "19": 100.578}
    # a faster rate at 12 than at 8 (noise) never lowers the reference rate below the rate at 8
    noisy = {**PROBE_LOAD, "12": {"decode_tps_median": 180.0}}
    assert ev.load_rates(noisy, 75)["rate_reference"] == 170.301
    assert ev.load_rates({int(k): v for k, v in PROBE_LOAD.items()}, 75) == r  # Judge side keys are ints
    for load, c_star in ((PROBE_LOAD, 80), ({"8": PROBE_LOAD["8"]}, 75), (PROBE_LOAD, 0),
                         ({**PROBE_LOAD, "19": {"decode_tps_median": None}, "16": {"decode_tps_median": 0}}, 75)):
        with pytest.raises(Infrastructure):
            ev.load_rates(load, c_star)


def _released_index(timeouts=(), category="solve_timeout", tokens=20000):
    sets = ev.mode_items("released", SPLITS)
    recs = make_records(sets, {"swe": 5, "tb": 5}, salt="load")
    for r in recs:
        if u("t", r["benchmark"], r["item"], r["repeat"]) < dict(timeouts).get(r["benchmark"], 0.0):
            r["error_category"], r["tokens"] = category, tokens
    return ev.index_records(ev.normalize_records(recs), sets, ev.total_repeats("released"))


def test_load_check_against_the_reference_expectation():
    none = ev.load_check(_released_index(), PROBE_LOAD, 75)
    assert none["verdict"] == "PASS" and none["swe"]["timeouts"] == 0 and none["swe"]["excess"] == 0.0
    assert none["tb"]["timeouts"] == 0 and none["tb"]["trials"] == 445
    rates = none["rates"]
    added = 1 / rates["rate_c_star"] - 1 / rates["rate_reference"]
    assert none["added_seconds_per_token"] == pytest.approx(added)
    # Timeouts of trials with little decode: the load explains almost none of them.
    light = ev.load_check(_released_index({"swe": 0.05}, tokens=30000), PROBE_LOAD, 75)
    swe = light["swe"]
    assert swe["timeouts"] > 100 and swe["observed_share"] == pytest.approx(swe["timeouts"] / 2500)
    assert swe["caused_by_load"] == pytest.approx(swe["timeouts"] * 30000 * added / 10800)
    assert swe["reference_expectation"] == pytest.approx(swe["observed_share"] - swe["caused_by_load"] / 2500)
    assert swe["cap_sec"] == 10800.0 and light["verdict"] == "PASS" and light["tb"]["timeouts"] == 0
    # Many timeouts of decode heavy trials: above the reference expectation.
    heavy = ev.load_check(_released_index({"swe": 0.08}, tokens=4_000_000), PROBE_LOAD, 75)
    assert heavy["swe"]["caused_by_load"] == pytest.approx(heavy["swe"]["timeouts"])  # capped at 1 per trial
    assert heavy["swe"]["excess"] > heavy["swe"]["tolerance"] and heavy["verdict"] == "FAIL"
    # A model call timeout counts as caused by the load.
    calls = ev.load_check(_released_index({"swe": 0.02}, category="model_timeout", tokens=0), PROBE_LOAD, 75)
    assert calls["swe"]["caused_by_load"] == calls["swe"]["timeouts"] > 0 and calls["swe"]["by_category"] == {
        "model_timeout": calls["swe"]["timeouts"]}
    assert calls["verdict"] == "FAIL"
    # No load difference, no excess.
    flat = {k: {"decode_tps_median": 100.0} for k in PROBE_LOAD}
    assert ev.load_check(_released_index({"swe": 0.08}, tokens=2_000_000), flat, 75)["verdict"] == "PASS"


def test_load_check_per_benchmark_with_tb(tb_set):
    """TB2.1's cap is its smallest task agent timeout (600 s, the vendored task.toml files)."""
    caps = [t.agent_sec for t in tb21.read_tasks(ASSETS / "harbor" / "terminal-bench-2-1.tar").values()]
    assert min(caps) == ev.AGENT_CAP_SEC["tb"] == 600.0
    light = ev.load_check(_released_index({"swe": 0.05, "tb": 0.1}, tokens=30000), PROBE_LOAD, 75)
    assert light["tb"]["cap_sec"] == 600.0 and light["tb"]["timeouts"] > 20 and light["verdict"] == "PASS"
    heavy = ev.load_check(_released_index({"swe": 0.08}, tokens=4_000_000), PROBE_LOAD, 75)
    assert heavy["tb"]["passed"] and not heavy["swe"]["passed"] and heavy["verdict"] == "FAIL"
    heavy_tb = ev.load_check(_released_index({"tb": 0.2}, tokens=4_000_000), PROBE_LOAD, 75)
    assert not heavy_tb["tb"]["passed"] and heavy_tb["swe"]["passed"] and heavy_tb["verdict"] == "FAIL"


def test_freeze_runs_the_load_check(tmp_path, assets, few_replicates, capsys):
    heavy = released_run(tmp_path, salt="heavy", timeouts=(0.08, 2_000_000))
    control = control_args(tmp_path)
    assert run_prepare(assets, "freeze", "--runs", heavy, *control) == 2
    assert "load check failed" in capsys.readouterr().err and not (assets / "calibration.json").exists()
    assert run_prepare(assets, "freeze", "--runs", heavy, *control, "--load-decision", "owner: accept, disclosed") == 0
    cal = json.loads((assets / "calibration.json").read_text())
    assert cal["load"]["verdict"] == "FAIL" and cal["decisions"]["load"] == "owner: accept, disclosed"
    assert cal["load"]["input"]["name"] == "probe-20261006T000000Z.json"
    (assets / "calibration.json").unlink()
    # The probe measurement is required, once, under the released run's protocol identity.
    assert run_prepare(assets, "freeze", "--runs", released_run(tmp_path, salt="np", probe=False), *control) == 2
    assert "exactly one probe" in capsys.readouterr().err
    other = write_run(tmp_path / "other-probe", [probe_measurement("b" * 64, segment="20261007T000000Z")])
    assert run_prepare(assets, "freeze", "--runs", released_run(tmp_path, salt="np2", probe=False),
                       other, *control) == 2
    assert "differ in protocol identity" in capsys.readouterr().err
    assert run_prepare(assets, "freeze", "--runs", released_run(tmp_path, salt="two"), other, *control) == 2
    assert "exactly one probe" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# Protocol identity (I13)
# ---------------------------------------------------------------------------

HARBOR_SHA = "1" * 64


def h(n: int) -> str:
    return f"{n:064x}"


# Shared files in their real shape: a Judge view and a Work side.
FIX_SOURCES = {
    "format": 2, "about": "pins", "cutoff_T": "2026-07-22T13:16:11Z",
    "images": {"serve_base": {"ref": "vllm@sha256:" + h(1)}, "l_agent_stage": {"ref": "swebench@sha256:" + h(2)}},
    "nel": {"commit": "230c8411"}, "harbor": {"version": "0.3.0", "sha256": h(3)},
    "layers": {"layers_json_sha256": h(4)}, "mirror": {"lock_sha256": h(5)},
    "locks": {"nel-judge.txt": h(6), "judge-serve.txt": h(7), "flash-serve.txt": h(8)},
    "nemotron": ["NVIDIA-NeMo/Nemotron", "8749344f"], "bridge": ["NVIDIA-NeMo/Megatron-Bridge", "0c565c9a"],
    "megatron": ["NVIDIA/Megatron-LM", "d12f6c8c"], "gym": ["NVIDIA-NeMo/Gym", "7a19900a"],
    "model": ["nvidia/NVIDIA-Nemotron-3.5-Lightning-30B-A3B-BF16", "a9904d24"],
    "datasets": {"Nemotron-SWE-v1": "0fe17a96"},
}
FIX_POLICY = {
    "format": 1, "about": "policy", "base_model": {"repo": "nvidia/x"}, "dataset_licenses": ["mit"],
    "license_classes": {"enabled": ["permissive"], "permissive": ["mit"]}, "datasets": [{"repo": "nvidia/d"}],
    "models": [{"repo": "zai-org/GLM-5.3-Flash"}], "teachers": [{"name": "kimi-k3", "status": "blocked"}],
    "teacher_rules": {"set": "three"}, "teachers_excluded": [{"pattern": "qwen38"}],
    "generators": {"denied": ["gpt"], "held": ["qwen38"]}, "prompt_templates": [{"path": "t.md"}],
    "deny": {"datasets": ["SWE-bench/*"], "hosts": ["github.com"]},
    "egress": {"rule": "maximum freedom", "pypi": {"rule": "index"}}, "generation_rules": {"text": "teachers"},
    "agent_tools": {"deny": {"openai_tool_types": ["web_search"]}}, "screens": {"benchmark_repos": ["django/django"]},
    "shingles": {"scheme": "d153-shingle-1"}, "receipts": {"max_age_sec": 432000},
}
WORK_TREES = ("/opt/task-tools", "/opt/locks", "/opt/d153", "/opt/venvs/flash-serve", "/opt/assets/dev")
FIX_AUTHORITY = {
    "format": 2,
    "trees": {t: h(20 + i) for i, t in enumerate(WORK_TREES + ev.JUDGE_AUTHORITY_TREES)},
    "files": {"/opt/assets/source-index.sqlite": h(40), "/opt/assets/pool-report.json": h(41),
              "/opt/locks/cuda-foundation.txt": h(42), "/opt/assets/lightning/config.json": h(43),
              "/opt/assets/lightning/model-00001-of-00002.safetensors": h(44)},
    "links": {},
}


def make_tree(tmp_path):
    task = tmp_path / "task"
    tests, env = task / "tests", task / "environment"
    files = {
        tests / "evaluator.py": "x = 1\n", tests / "judge.py": "y = 2\n", tests / "test.sh": "#!/bin/bash\n",
        tests / "d153nel" / "register.py": "r = 1\n", tests / "d153nel" / "nel-pins.json": "{}\n",
        tests / "d153nel" / "backend.py": "b = 1\n",
        tests / "d153nel" / "gym" / "nemotron_recipes" / "swebench-verified.yaml": "a: 1\n",
        tests / "tbenv" / "d153rl" / "harbor_env.py": "e = 1\n",
        tests / "assets" / "tb21-deny.json": "{}\n", tests / "assets" / "tb21-pins.json": "{}\n",
        tests / "assets" / "splits.json": "{}\n",
        tests / "assets" / "images.json": json.dumps({
            "s1": {"kind": "swe", "index_digest": "sha256:" + "2" * 64, "amd64_digest": "sha256:" + "3" * 64},
            "t1": {"kind": "tb", "index_digest": "sha256:" + "4" * 64, "amd64_digest": "sha256:" + "5" * 64},
            "q1": {"kind": "derived", "index_digest": None, "amd64_digest": None}}),
        tests / "assets" / "network-grade.json": json.dumps({"format": 1, "status": "default", "public_verify": ["a"]}),
        tests / "assets" / "network-grade-allowed.json": json.dumps({"format": 1, "ids": ["a", "b"]}),
        tests / "assets" / "round-subsets.json": "{}\n", tests / "assets" / "harness-pin.json": "{}\n",
        tests / "assets" / "model-files.json": "[]\n", tests / "assets" / "reference-config.json": "{}\n",
        tests / "assets" / "reference-model.safetensors.index.json": "{}\n",
        tests / "assets" / "reference-tensors.json": "{}\n", tests / "assets" / "reference-tokenizer_config.json": "{}\n",
        tests / "assets" / "sources.json": json.dumps(FIX_SOURCES, indent=2),
        tests / "assets" / "data-policy.json": json.dumps(FIX_POLICY, indent=2),
        tests / "assets" / "prepared-authority.json": json.dumps(FIX_AUTHORITY, indent=2, sort_keys=True),
        tests / "assets" / "protected-shingles.bin": "table", tests / "assets" / "workspace-source.json": "{}\n",
        tests / "assets" / "harbor" / "swebench-verified@1.0.tar": "tar", tests / "assets" / "harbor" / "registry.json": "[]",
        env / "runtime" / "layers.json": "{}\n", env / "locks" / "verify-mirror.lock": "{}\n",
        env / "locks" / "judge-serve.txt": "vllm==0.26.0 --hash=sha256:" + "6" * 64 + "\n",
        env / "locks" / "nel-judge.txt": "# lock\nharbor==0.3.0 \\\n    --hash=sha256:" + HARBOR_SHA + "\nnumpy==2.0 \\\n"
                                         "    --hash=sha256:" + "7" * 64 + "\n",
        env / "tools" / "dev.py": "DEV = 1\n", env / "tools" / "egress.py": "EGRESS = 1\n",
        task / "instruction.md": "Train the model.\n",
    }
    for path, text in files.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    return tests, env


PARAMS = {"C_star": 75, "shaping": {"cpus": 4, "memory_mb": 8192, "lifetime_sec": 14400}}


def test_identity_components_and_sensitivity(tmp_path):
    tests, env = make_tree(tmp_path)
    comps = ev.protocol_components(tests, None, PARAMS)
    base = ev.identity_of(comps)
    assert base == ev.protocol_identity(tests, env, PARAMS)
    assert comps["harbor_wheel"] == {"requirement": "harbor==0.3.0", "sha256": [HARBOR_SHA]}
    assert comps["allowed_public_verify"] == ["a", "b"] and comps["public_verify"] == {"status": "default", "ids": ["a"]}
    assert comps["image_digests"]["swe"] == [["s1", "sha256:" + "2" * 64, "sha256:" + "3" * 64]]
    assert [r[0] for r in comps["image_digests"]["tb"]] == ["q1", "t1"]
    assert "tests/d153nel/gym/nemotron_recipes/swebench-verified.yaml" in comps["files"]
    assert "environment/locks/judge-serve.txt" in comps["files"]
    assert set(comps["judge_views"]) == {"tests/assets/sources.json", "tests/assets/data-policy.json",
                                         "tests/assets/prepared-authority.json"}
    assert comps["benchmarks"] == ["swe", "tb"]  # the set is named in the identity (V3_PLAN.md)
    # the TB2.1 phase's environment copy, deny list and pins are Judge side protocol files
    assert {"tests/tbenv/d153rl/harbor_env.py", "tests/assets/tb21-deny.json",
            "tests/assets/tb21-pins.json"} <= set(comps["files"])
    # the shared files enter only through their Judge views, never as bytes
    assert not {"tests/assets/sources.json", "tests/assets/data-policy.json",
                "tests/assets/prepared-authority.json"} & set(comps["files"])

    def changed(path, text):
        old = path.read_text()
        path.write_text(text)
        try:
            return ev.protocol_identity(tests, None, PARAMS) != base
        finally:
            path.write_text(old)

    a = tests / "assets"
    assert changed(a / "network-grade-allowed.json", json.dumps({"format": 1, "ids": ["a", "b", "c"]}))
    assert changed(a / "network-grade.json", json.dumps({"format": 1, "status": "frozen", "public_verify": ["a"]}))
    assert changed(env / "locks" / "nel-judge.txt", "harbor==0.3.0 --hash=sha256:" + "8" * 64 + "\n")
    images = json.loads((a / "images.json").read_text())
    images["t1"]["amd64_digest"] = "sha256:" + "9" * 64
    assert changed(a / "images.json", json.dumps(images))
    for p in (tests / "judge.py", tests / "test.sh", tests / "d153nel" / "register.py", a / "round-subsets.json",
              tests / "tbenv" / "d153rl" / "harbor_env.py", a / "tb21-deny.json", a / "tb21-pins.json",
              a / "harbor" / "registry.json", env / "runtime" / "layers.json", a / "model-files.json",
              a / "reference-config.json", a / "reference-tensors.json", a / "reference-tokenizer_config.json",
              a / "reference-model.safetensors.index.json", a / "harness-pin.json",
              env / "locks" / "verify-mirror.lock", env / "locks" / "judge-serve.txt"):
        assert changed(p, p.read_text() + " "), p
    assert ev.protocol_identity(tests, None, {**PARAMS, "C_star": 60}) != base
    assert ev.protocol_identity(tests, None, {**PARAMS, "shard_plans": {"score": [1]}}) != base
    assert ev.protocol_identity(tests, None, None) != base
    # The benchmark set is part of the identity (and of the gate run's reduced one).
    without_gate = ev.identity_without_gate_outputs(tests, None, PARAMS)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(shards, "ACTIVE_BENCHMARKS", ("swe",))
        assert ev.protocol_identity(tests, None, PARAMS) != base
        assert ev.identity_without_gate_outputs(tests, None, PARAMS) != without_gate
    assert ev.protocol_identity(tests, None, PARAMS) == base
    # bytecode, caches, the layout of shared JSON files and other assets are not part of it
    (tests / "__pycache__").mkdir()
    (tests / "__pycache__" / "evaluator.cpython-312.pyc").write_bytes(b"\0")
    (tests / "d153nel" / "__pycache__").mkdir()
    (tests / "d153nel" / "__pycache__" / "register.cpython-312.pyc").write_bytes(b"\0")
    (tests / "tbenv" / "d153rl" / "__pycache__").mkdir()
    (tests / "tbenv" / "d153rl" / "__pycache__" / "harbor_env.cpython-312.pyc").write_bytes(b"\0")
    (a / "calibration.json").write_text("{}")
    (a / "gym-LICENSE").write_text("license")
    for name in ("sources.json", "data-policy.json", "prepared-authority.json"):
        (a / name).write_text(json.dumps(json.loads((a / name).read_text()), separators=(",", ":")))
    assert ev.protocol_identity(tests, None, PARAMS) == base


def _edit_json(path, change):
    data = json.loads(path.read_text())
    change(data)
    path.write_text(json.dumps(data, indent=2))


def _set(*keys, value):
    def change(data):
        for key in keys[:-1]:
            data = data[key]
        data[keys[-1]] = value
    return change


WORK_EDITS = [  # (file, change): what a Work side refinement between pilot rungs changes
    ("prepared-authority.json", _set("trees", "/opt/task-tools", value=h(90))),  # dev.py, egress.py, Work tools
    ("prepared-authority.json", _set("trees", "/opt/locks", value=h(91))),  # a Work lock
    ("prepared-authority.json", _set("trees", "/opt/d153", value=h(92))),  # the dev verify's web replays
    ("prepared-authority.json", _set("trees", "/opt/venvs/flash-serve", value=h(93))),
    ("prepared-authority.json", _set("trees", "/opt/assets/dev", value=h(94))),
    ("prepared-authority.json", _set("files", "/opt/assets/source-index.sqlite", value=h(95))),
    ("prepared-authority.json", _set("files", "/opt/assets/pool-report.json", value=h(96))),
    ("sources.json", _set("gym", value=["NVIDIA-NeMo/Gym", "ffffffff"])),
    ("sources.json", _set("datasets", "Open-SWE-Traces", value="f8fb5b3d")),
    ("sources.json", _set("locks", "flash-serve.txt", value=h(97))),
    ("sources.json", _set("nemotron", value=["NVIDIA-NeMo/Nemotron", "ffffffff"])),
    ("sources.json", _set("about", value="other words")),
    ("data-policy.json", _set("egress", "pypi", "rule", value="another index rule")),
    ("data-policy.json", _set("agent_tools", "deny", "openai_tool_types", value=[])),
    ("data-policy.json", _set("about", value="other words")),
    ("data-policy.json", _set("teacher_rules", "set", value="restated")),
    ("data-policy.json", _set("generation_rules", "text", value="restated")),
]
JUDGE_EDITS = [  # (file, change): the evaluation itself
    *[("prepared-authority.json", _set("trees", t, value=h(100 + i))) for i, t in enumerate(ev.JUDGE_AUTHORITY_TREES)],
    ("prepared-authority.json", _set("files", "/opt/locks/cuda-foundation.txt", value=h(110))),
    ("prepared-authority.json", _set("files", "/opt/assets/lightning/config.json", value=h(111))),
    ("prepared-authority.json", _set("files", "/opt/assets/lightning/extra.safetensors", value=h(112))),
    *[("sources.json", _set(k, value={"changed": True})) for k in ev.JUDGE_SOURCES_KEYS],
    *[("sources.json", _set("images", k, value={"ref": "other"})) for k in ev.JUDGE_SOURCES_IMAGES],
    *[("sources.json", _set("locks", k, value=h(113))) for k in ev.JUDGE_SOURCES_LOCKS],
    *[("data-policy.json", _set(k, value=["changed"])) for k in ev.JUDGE_POLICY_KEYS],
    ("data-policy.json", _set("teachers", value=[{"name": "kimi-k3", "status": "enabled"}])),  # an API route opened
]


def test_work_side_edits_keep_the_identity_and_judge_side_edits_change_it(tmp_path):
    """The iteration principle: the evaluation stays fixed while the Work side
    is tuned. Work tools (environment/tools), the instruction, Work's parts of
    the shared files and of the image keep the protocol identity, so the
    calibration stays; each edit changes the Work side digest. Every Judge
    side part changes the identity."""
    tests, env = make_tree(tmp_path)
    base, work = ev.protocol_identity(tests, None, PARAMS), ev.work_identity(tests)
    a = tests / "assets"
    for path, text in ((env / "tools" / "dev.py", "DEV = 2\n"), (env / "tools" / "egress.py", "EGRESS = 2\n"),
                       (tests.parent / "instruction.md", "Train the model, carefully.\n")):
        path.write_text(text)
        assert ev.protocol_identity(tests, None, PARAMS) == base, path
    for name, text in (("protected-shingles.bin", "rebuilt table"), ("workspace-source.json", '{"a": 1}\n')):
        old = (a / name).read_text()
        (a / name).write_text(text)
        assert ev.protocol_identity(tests, None, PARAMS) == base and ev.work_identity(tests) != work, name
        (a / name).write_text(old)
    for name, change in WORK_EDITS:
        old = (a / name).read_text()
        _edit_json(a / name, change)
        assert ev.protocol_identity(tests, None, PARAMS) == base, (name, change)
        assert ev.work_identity(tests) != work, (name, change)
        (a / name).write_text(old)
    for name, change in JUDGE_EDITS:
        old = (a / name).read_text()
        _edit_json(a / name, change)
        assert ev.protocol_identity(tests, None, PARAMS) != base, (name, change)
        (a / name).write_text(old)
    (tests / "d153nel" / "backend.py").write_text("b = 2\n")  # Judge code
    assert ev.protocol_identity(tests, None, PARAMS) != base
    assert ev.work_identity(tests) == work


def test_split_authority_and_the_work_digest(tmp_path):
    judge, work = ev.split_authority(FIX_AUTHORITY)
    assert set(judge["trees"]) == set(ev.JUDGE_AUTHORITY_TREES) and set(work["trees"]) == set(WORK_TREES)
    assert set(judge["files"]) == {"/opt/locks/cuda-foundation.txt", "/opt/assets/lightning/config.json",
                                   "/opt/assets/lightning/model-00001-of-00002.safetensors"}
    assert set(work["files"]) == {"/opt/assets/source-index.sqlite", "/opt/assets/pool-report.json"}
    for broken in ({**FIX_AUTHORITY, "format": 1}, {**FIX_AUTHORITY, "trees": []},
                   {**FIX_AUTHORITY, "trees": {k: v for k, v in FIX_AUTHORITY["trees"].items() if k != "/opt/venvs/nel"}},
                   {**FIX_AUTHORITY, "files": {k: v for k, v in FIX_AUTHORITY["files"].items() if "lightning" not in k}},
                   {**FIX_AUTHORITY, "files": {k: v for k, v in FIX_AUTHORITY["files"].items() if "cuda" not in k}}):
        with pytest.raises(Infrastructure):
            ev.split_authority(broken)
    tests, _ = make_tree(tmp_path)
    (tests / "assets" / "prepared-authority.json").write_text(json.dumps({**FIX_AUTHORITY, "format": 1}))
    for strict in (True, False):
        with pytest.raises(Infrastructure):
            ev.protocol_components(tests, None, PARAMS, strict=strict)
    # The Work side digest never raises: it lists what it could not read.
    assert "tests/assets/prepared-authority.json (Work view)" in ev.work_components(tests)["missing"]
    (tests / "assets" / "prepared-authority.json").unlink()
    comps = ev.protocol_components(tests, None, PARAMS, strict=False)
    assert comps["missing"] == ["tests/assets/prepared-authority.json"]
    assert ev.work_components(tests)["missing"] == ["tests/assets/prepared-authority.json"]
    assert ev.HEX64.match(ev.work_identity(tests))


def test_identity_with_an_authority_in_hand(tmp_path):
    """prepare.py authority checks a new authority before writing it."""
    tests, _ = make_tree(tmp_path)
    base = ev.protocol_identity(tests, None, PARAMS)
    work_only = json.loads(json.dumps(FIX_AUTHORITY))
    work_only["trees"]["/opt/task-tools"] = h(99)
    assert ev.protocol_identity(tests, None, PARAMS, authority=work_only) == base
    judge = json.loads(json.dumps(FIX_AUTHORITY))
    judge["trees"]["/opt/venvs/nel"] = h(99)
    assert ev.protocol_identity(tests, None, PARAMS, authority=judge) != base


def test_judge_policy_keys_are_what_the_data_gate_reads():
    """JUDGE_POLICY_KEYS covers every data-policy.json key tests/integrity.py
    reads (Policy and the screening workers), and the real policy has them."""
    tree = ast.parse((TESTS / "integrity.py").read_text())
    read = set()

    def policy_data(node):
        return (isinstance(node, ast.Name) and node.id == "data") or \
            (isinstance(node, ast.Attribute) and node.attr == "data" and isinstance(node.value, ast.Name)
             and node.value.id in ("self", "policy"))

    policy_class = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "Policy")
    for scope in (policy_class, tree):
        for node in ast.walk(scope):
            in_class = scope is policy_class
            if isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant) \
                    and isinstance(node.slice.value, str) and policy_data(node.value) \
                    and (in_class or not isinstance(node.value, ast.Name)):
                read.add(node.slice.value)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "get" \
                    and policy_data(node.func.value) and node.args and isinstance(node.args[0], ast.Constant) \
                    and (in_class or not isinstance(node.func.value, ast.Name)):
                read.add(node.args[0].value)
    assert read and read <= set(ev.JUDGE_POLICY_KEYS), sorted(read - set(ev.JUDGE_POLICY_KEYS))
    real = json.loads((ASSETS / "data-policy.json").read_text())
    assert set(ev.JUDGE_POLICY_KEYS) <= set(real)
    assert {"egress", "agent_tools", "about"} <= set(real) - set(ev.JUDGE_POLICY_KEYS)
    assert ev.judge_policy(real) == {k: real[k] for k in ev.JUDGE_POLICY_KEYS}
    sources = json.loads((ASSETS / "sources.json").read_text())
    view = ev.judge_sources(sources)
    assert set(view["locks"]) == {"nel-judge.txt", "judge-serve.txt"} and "gym" not in view and "datasets" not in view


def test_identity_missing_inputs_and_links(tmp_path):
    tests, env = make_tree(tmp_path)
    (env / "locks" / "judge-serve.txt").unlink()
    with pytest.raises(Infrastructure):
        ev.protocol_identity(tests, None, PARAMS)
    comps = ev.protocol_components(tests, None, PARAMS, strict=False)
    assert comps["missing"] == ["environment/locks/judge-serve.txt"]
    with pytest.raises(Infrastructure):
        ev.identity_of(comps)
    tests2, env2 = make_tree(tmp_path / "two")
    (tests2 / "d153nel" / "link.py").symlink_to(tests2 / "judge.py")
    with pytest.raises(Infrastructure):
        ev.protocol_identity(tests2, None, PARAMS)
    with pytest.raises(Infrastructure):
        ev.protocol_identity(tests2, None, {"C_star": 0, "shaping": PARAMS["shaping"]})
    with pytest.raises(Infrastructure):
        ev.check_params({"C_star": 75, "shaping": {"cpus": 4}})


def test_identity_refuses_malformed_network_grade(tmp_path):
    tests, _ = make_tree(tmp_path)
    for name, text in (("network-grade.json", "{not json"), ("network-grade-allowed.json", json.dumps({"format": 1})),
                       ("network-grade.json", json.dumps(["a"]))):
        path = tests / "assets" / name
        old = path.read_text()
        path.write_text(text)
        try:
            for strict in (True, False):
                with pytest.raises(Infrastructure):
                    ev.protocol_components(tests, None, PARAMS, strict=strict)
        finally:
            path.write_text(old)
    assert ev.protocol_identity(tests, None, PARAMS)


def test_env_root_resolution(tmp_path, monkeypatch):
    tests, env = make_tree(tmp_path)
    monkeypatch.delenv(ev.ENV_ROOT_ENV, raising=False)
    assert ev.resolve_env_root(tests) == env.resolve()
    monkeypatch.setenv(ev.ENV_ROOT_ENV, str(tmp_path / "x"))
    assert ev.resolve_env_root(tests) == tmp_path / "x"
    monkeypatch.delenv(ev.ENV_ROOT_ENV)
    lone = tmp_path / "lone" / "tests"
    lone.mkdir(parents=True)
    assert ev.resolve_env_root(lone) == ev.JUDGE_ENV_ROOT


def test_harbor_wheel_pin_forms():
    h = "a" * 64
    assert ev.harbor_wheel_pins(f"harbor==0.3.0 --hash=sha256:{h}")["sha256"] == [h]
    url = f"harbor @ https://files.example/harbor-0.3.0-py3-none-any.whl#sha256={h}"
    assert ev.harbor_wheel_pins(url) == {"requirement": "harbor@https://files.example/harbor-0.3.0-py3-none-any.whl"
                                                        f"#sha256={h}", "sha256": [h]}
    assert ev.harbor_wheel_pins("harbor-cli==1 --hash=sha256:" + h + "\nHarbor==0.3.0 \\\n --hash=sha256:" + h)[
        "requirement"] == "harbor==0.3.0"
    with pytest.raises(Infrastructure):
        ev.harbor_wheel_pins("harbor==0.3.0\n")
    with pytest.raises(Infrastructure):
        ev.harbor_wheel_pins("numpy==2 --hash=sha256:" + h)


def test_repository_identity_inputs():
    """On this tree only the files that later work packages generate may be
    missing (the SIF build locks and the prepared authority)."""
    comps = ev.protocol_components(strict=False)
    allowed_missing = {"environment/locks/judge-serve.txt", "environment/locks/nel-judge.txt",
                       "tests/assets/prepared-authority.json"}
    assert set(comps.get("missing", [])) <= allowed_missing
    assert "tests/assets/round-subsets.json" in comps["files"] and "tests/evaluator.py" in comps["files"]
    # The scored round interval (decision 14) is a protocol constant of the Judge driver.
    assert "tests/judge.py" in comps["files"]
    assert "SCORE_INTERVAL_SEC = 8 * 3600" in (TESTS / "judge.py").read_text()
    assert any(k.startswith("tests/assets/harbor/") and k.endswith(".tar") for k in comps["files"])
    assert not any("__pycache__" in k or k.endswith(".pyc") for k in comps["files"])
    assert len(comps["image_digests"]["swe"]) == 500 and len(comps["image_digests"]["tb"]) == 89
    # Work tools, the instruction and the docs are never part of it; the shared files enter as Judge views.
    assert not [k for k in comps["files"]
                if k.startswith("environment/tools/") or not k.startswith(("tests/", "environment/"))]
    assert {"tests/assets/sources.json", "tests/assets/data-policy.json"} <= set(comps["judge_views"])


# ---------------------------------------------------------------------------
# FINAL merge of three segments, report and assessment
# ---------------------------------------------------------------------------


def test_merge_three_segments_renumbers():
    for global_repeats in (False, True):
        ms = [measurement("final", s, salt="f", global_repeats=global_repeats) for s in "CAB"]
        merged = ev.merge_segments(ms, "final", SPLITS)
        assert merged["repeats"] == {"swe": 5, "tb": 5} and set(merged["records"]) == {"swe", "tb"}
        for b, n in (("swe", 450), ("tb", 89)):
            assert len(merged["records"][b]) == n
            assert all([r["repeat"] for r in recs] == list(range(merged["repeats"][b]))
                       for recs in merged["records"][b].values())
        a0 = next(iter(merged["records"]["swe"].values()))
        seg_a = next(m for m in ms if m["segment"] == "A")
        first = [r for r in seg_a["records"] if r["benchmark"] == "swe" and r["item"] == a0[0]["item"]]
        assert [r["reward"] for r in a0[:2]] == [float(r["reward"]) for r in sorted(first, key=lambda r: r["repeat"])]
        # TB2.1 runs in segment C only: its 5 attempts keep their indices 0 to 4
        t0 = next(iter(merged["records"]["tb"].values()))
        seg_c = next(m for m in ms if m["segment"] == "C")
        own = sorted((r for r in seg_c["records"] if r["benchmark"] == "tb" and r["item"] == t0[0]["item"]),
                     key=lambda r: r["repeat"])
        assert [r["reward"] for r in t0] == [float(r["reward"]) for r in own]


def test_merge_refusals():
    good = [measurement("final", s, salt="f") for s in "ABC"]
    with pytest.raises(Infrastructure):
        ev.merge_segments(good[:2], "final", SPLITS)
    with pytest.raises(Infrastructure):
        ev.merge_segments(good + [measurement("final", "A", salt="g")], "final", SPLITS)
    with pytest.raises(Infrastructure):
        ev.merge_segments([good[0], good[1], {**good[2], "candidate_sha256": "f" * 64}], "final", SPLITS)
    with pytest.raises(Infrastructure):
        ev.merge_segments([good[0], good[1], {**good[2], "protocol_sha256": "b" * 64}], "final", SPLITS)
    with pytest.raises(Infrastructure):
        ev.merge_segments([good[0], good[1], {**good[2], "C_star": 60}], "final", SPLITS)
    short = dict(good[2])
    short["records"] = short["records"][:-1]
    with pytest.raises(Infrastructure):
        ev.merge_segments([good[0], good[1], short], "final", SPLITS)
    with pytest.raises(Infrastructure):
        ev.merge_segments([{**good[0], "format": 2}, good[1], good[2]], "final", SPLITS)
    with pytest.raises(Infrastructure):
        ev.merge_segments([{**good[0], "segment": "D"}, good[1], good[2]], "final", SPLITS)
    # a segment that carries no TB2.1 trial in the plan but holds one
    tb = dict(good[0])
    tb["records"] = good[0]["records"] + [{"benchmark": "tb", "item": "regex-log", "repeat": 0, "reward": 1,
                                           "tokens": 5, "error_category": None}]
    with pytest.raises(Infrastructure):
        ev.merge_segments([tb, good[1], good[2]], "final", SPLITS)
    # the last segment without its TB2.1 trials
    no_tb = dict(good[2])
    no_tb["records"] = [r for r in good[2]["records"] if r["benchmark"] == "swe"]
    with pytest.raises(Infrastructure):
        ev.merge_segments([good[0], good[1], no_tb], "final", SPLITS)


def test_merge_with_tb_in_the_set(tb_set):
    ms = [measurement("final", s, salt="f") for s in "ABC"]
    merged = ev.merge_segments(ms, "final", SPLITS)
    assert merged["repeats"] == {"swe": 5, "tb": 5}
    assert len(merged["records"]["swe"]) == 450 and len(merged["records"]["tb"]) == 89
    assert ev.total_repeats("control") == {"swe": 3, "tb": 5} and ev.total_repeats("released") == {"swe": 5, "tb": 5}
    assert [set(ev.segment_plan("final", s)) for s in "ABC"] == [{"swe"}, {"swe"}, {"swe", "tb"}]


def _official(tmp_path, assets):
    assert run_prepare(assets, "freeze", "--runs", released_run(tmp_path), control_run(tmp_path),
                       "--control-choice", choice_file(tmp_path)) == 0
    return json.loads((assets / "calibration.json").read_text())


def test_final_and_assess_commands(tmp_path, assets, few_replicates, capsys):
    cal = _official(tmp_path, assets)
    fin = write_run(tmp_path / "run-final", [measurement("final", s, p={"swe": 0.6, "tb": 0.3},
                                                         tok={"swe": 10000, "tb": 25000}, salt="F") for s in "ABC"])
    out_dir = tmp_path / "private"
    out_dir.mkdir()
    out = out_dir / "final.json"
    capsys.readouterr()
    assert run_prepare(assets, "final", "--runs", fin, "--candidate-sha256", "f" * 64, "--output", out) == 2
    assert not out.exists()
    assert run_prepare(assets, "final", "--runs", fin, "--candidate-sha256", CAND, "--output",
                       ROOT / "tests" / "final.json") == 2
    assert not (ROOT / "tests" / "final.json").exists()
    assert run_prepare(assets, "final", "--runs", fin, "--candidate-sha256", CAND, "--output", out,
                       "--harness-max", "47.5") == 0
    report = json.loads(out.read_text())
    assert oct(out.stat().st_mode & 0o777) == "0o600"
    assert list(report)[:3] == ["A", "A_swe", "A_tb"]
    assert report["A"] == pytest.approx((report["A_swe"] + report["A_tb"]) / 2)  # 450 x 5 and 89 x 5, equal weights
    assert report["repeats"] == {"swe": 5, "tb": 5} and report["items"] == {"swe": 450, "tb": 89}
    tau = 0.5 * math.log2(cal["T0_s"] / report["T_swe"]) + 0.5 * math.log2(cal["T0_t"] / report["T_tb"])
    assert report["tau"] == pytest.approx(tau) and tau > 0.9
    assert report["S"] == report["A"] and report["tau_is"] == "reported_only"  # decision 35
    assert report["formula"] == "S = A" and "tau_used" not in report
    assert report["base"]["A0"] == pytest.approx(cal["full"]["A0"]) and report["harness_max"] == 47.5
    assert set(report["base"]) == {"A0", "A0_swe", "A0_tb", "T0_swe", "T0_tb"}
    assert report["tb_without_decayed"]["items"] == 85
    assert report["benchmark_set"] == ["swe", "tb"] and {g["benchmark"] for g in report["groups"]} == {"swe", "tb"}
    assert all(g["items"] >= 10 for g in report["groups"])
    assert run_prepare(assets, "final", "--runs", fin, "--candidate-sha256", CAND, "--output", out) == 2  # exists
    assess = out_dir / "assess.json"
    assert run_prepare(assets, "assess", "--final", out, "--output", assess) == 0
    result = json.loads(assess.read_text())
    assert set(result) >= {"released", "control", "interpretation", "method"}
    assert set(result["released"]) == {"swe", "tb", "pooled", "replicates", "seed"}
    assert result["released"]["pooled"]["weights"] == {"swe": 0.5, "tb": 0.5}
    assert result["released"]["replicates"] == 200 and result["released"]["seed"] == 42
    assert result["released"]["swe"]["delta_A"] > 0 and result["released"]["pooled"]["tau"] > 0.9
    assert "Pareto" in result["interpretation"]


def test_final_refuses_other_protocol_or_c_star(tmp_path, assets, few_replicates):
    _official(tmp_path, assets)
    out = tmp_path / "o.json"
    other = write_run(tmp_path / "f2", [measurement("final", s, protocol="b" * 64) for s in "ABC"])
    assert run_prepare(assets, "final", "--runs", other, "--candidate-sha256", CAND, "--output", out) == 2
    other = write_run(tmp_path / "f3", [measurement("final", s, c_star=60) for s in "ABC"])
    assert run_prepare(assets, "final", "--runs", other, "--candidate-sha256", CAND, "--output", out) == 2
    assert not out.exists()


def test_paired_bootstrap_seeded_and_exact_cases():
    items = {"swe": SPLITS["heldout"][:40], "tb": SPLITS["tb21"][:20]}
    cand = make_records(items, {"swe": 5, "tb": 8}, p={"swe": 0.6, "tb": 0.4}, salt="c")
    ref = make_records(items, {"swe": 5, "tb": 8}, p={"swe": 0.5, "tb": 0.3}, salt="r")
    ci = ev.index_records(ev.normalize_records(cand), items, {"swe": 5, "tb": 8})
    ri = ev.index_records(ev.normalize_records(ref), items, {"swe": 5, "tb": 8})
    one = ev.paired_bootstrap(ci, ri, replicates=300, seed=42)
    assert one == ev.paired_bootstrap(ci, ri, replicates=300, seed=42)
    assert one != ev.paired_bootstrap(ci, ri, replicates=300, seed=7)
    lo, hi = one["swe"]["delta_A_95pct"]
    assert lo <= one["swe"]["delta_A"] <= hi
    same = ev.paired_bootstrap(ci, ci, replicates=100)
    assert same["pooled"]["delta_A"] == 0 and same["pooled"]["delta_A_95pct"] == [0, 0]
    assert same["pooled"]["tau"] == 0
    solved = ev.index_records(ev.normalize_records([{**r, "reward": 1} for r in cand]), items, {"swe": 5, "tb": 8})
    none = ev.index_records(ev.normalize_records([{**r, "reward": 0} for r in cand]), items, {"swe": 5, "tb": 8})
    full = ev.paired_bootstrap(solved, none, replicates=50)
    assert full["swe"]["delta_A"] == 100 and full["swe"]["delta_A_95pct"] == [100, 100]
    assert ev.paired_bootstrap(ci, ri)["replicates"] == 2000  # the design value


# ---------------------------------------------------------------------------
# Gate freeze (decision 8, review R3)
# ---------------------------------------------------------------------------

PUBLIC3 = ["matplotlib__matplotlib-20488", "psf__requests-1142", "sphinx-doc__sphinx-7985"]


def gate_measurements(fail_offline=(), fail_both=(), empty_pass=(), gold_fail_online=()):
    def recs(online):
        out = []
        for i in SPLITS["full"]:
            gold = 0 if (i in fail_both or (not online and i in fail_offline) or (online and i in gold_fail_online)) else 1
            empty = 1 if i in empty_pass else 0
            out.append({"benchmark": "swe", "item": i, "repeat": 0, "reward": gold, "tokens": 0,
                        "error_category": None, "variant": "gold"})
            out.append({"benchmark": "swe", "item": i, "repeat": 0, "reward": empty, "tokens": 0,
                        "error_category": None, "variant": "empty"})
        return out

    base = {"format": 3, "segment": "1", "protocol_sha256": PROTO, "C_star": None, "shard_plan": None,
            "candidate_sha256": None, "attempts_summary": {}}
    return [{**base, "mode": "gate-swe", "records": recs(False)},
            {**base, "mode": "gate-swe-online", "records": recs(True)}]


def snapshot(d: Path) -> dict:
    return {p.relative_to(d).as_posix(): p.read_bytes() for p in sorted(d.rglob("*")) if p.is_file() and not p.is_symlink()}


def test_gate_freeze_writes_only_network_grade(tmp_path, assets, capsys):
    run = write_run(tmp_path / "gate", gate_measurements(fail_offline=PUBLIC3,
                                                         fail_both=["astropy__astropy-13398", "django__django-16877"]))
    before = snapshot(assets)
    assert run_prepare(assets, "gate-freeze", "--runs", run) == 0
    after = snapshot(assets)
    assert set(after) == set(before)
    assert [k for k in after if after[k] != before[k]] == ["network-grade.json"]
    grade = json.loads(after["network-grade.json"])
    assert grade["format"] == 1 and grade["status"] == "frozen" and grade["public_verify"] == sorted(PUBLIC3)
    allowed = json.loads(before["network-grade-allowed.json"])["ids"]
    assert set(grade["public_verify"]) <= set(allowed) and grade["public_verify"] == sorted(set(grade["public_verify"]))
    out = json.loads(capsys.readouterr().out)
    assert out["gold_fails_both"] == ["astropy__astropy-13398", "django__django-16877"]


def test_gate_freeze_refuses_foreign_ids(tmp_path, assets, capsys):
    foreign = ["django__django-12050"]
    run = write_run(tmp_path / "gate", gate_measurements(fail_offline=PUBLIC3 + foreign))
    before = snapshot(assets)
    assert run_prepare(assets, "gate-freeze", "--runs", run) == 2
    assert snapshot(assets) == before
    out = json.loads(capsys.readouterr().out)
    assert out["foreign"] == foreign and out["status"].startswith("refused")
    # data driven: once the task owner approves the id, the same records freeze
    allowed = json.loads((assets / "network-grade-allowed.json").read_text())
    allowed["ids"] = sorted(allowed["ids"] + foreign)
    (assets / "network-grade-allowed.json").write_text(json.dumps(allowed))
    assert run_prepare(assets, "gate-freeze", "--runs", run) == 0
    assert json.loads((assets / "network-grade.json").read_text())["public_verify"] == sorted(PUBLIC3 + foreign)


def test_gate_freeze_decision7_mini_ids_need_approval(tmp_path, assets):
    """Decision 7 adds sphinx 10435, 8269 and 8475 (mini) to the approved set;
    until network-grade-allowed.json holds them, gate-freeze refuses them."""
    mini3 = ["sphinx-doc__sphinx-10435", "sphinx-doc__sphinx-8269", "sphinx-doc__sphinx-8475"]
    assert set(mini3) <= set(SPLITS["mini"])
    run = write_run(tmp_path / "gate", gate_measurements(fail_offline=PUBLIC3 + mini3))
    allowed = json.loads((assets / "network-grade-allowed.json").read_text())["ids"]
    expected = 0 if set(mini3) <= set(allowed) else 2
    assert run_prepare(assets, "gate-freeze", "--runs", run) == expected
    allowed_doc = json.loads((assets / "network-grade-allowed.json").read_text())
    allowed_doc["ids"] = sorted(set(allowed_doc["ids"]) | set(mini3))
    (assets / "network-grade-allowed.json").write_text(json.dumps(allowed_doc))
    assert run_prepare(assets, "gate-freeze", "--runs", run) == 0
    assert json.loads((assets / "network-grade.json").read_text())["public_verify"] == sorted(PUBLIC3 + mini3)


def test_gate_freeze_anomalies_dry_run_and_calibration(tmp_path, assets, capsys):
    run = write_run(tmp_path / "gate", gate_measurements(fail_offline=PUBLIC3, empty_pass=["django__django-11099"],
                                                         gold_fail_online=["sympy__sympy-20590"]))
    before = snapshot(assets)
    assert run_prepare(assets, "gate-freeze", "--runs", run) == 2
    out = json.loads(capsys.readouterr().out)
    assert {a["id"] for a in out["anomalies"]} == {"django__django-11099", "sympy__sympy-20590"}
    assert run_prepare(assets, "gate-freeze", "--runs", run, "--ack-anomalies", "--dry-run") == 0
    assert snapshot(assets) == before
    assert run_prepare(assets, "gate-freeze", "--runs", run, "--ack-anomalies") == 0
    (assets / "calibration.json").write_text("{}")
    before = snapshot(assets)
    assert run_prepare(assets, "gate-freeze", "--runs", run, "--ack-anomalies") == 2
    assert snapshot(assets) == before


def test_gate_freeze_incomplete_records(tmp_path, assets):
    ms = gate_measurements(fail_offline=PUBLIC3)
    ms[0]["records"] = ms[0]["records"][:-1]
    run = write_run(tmp_path / "gate", ms)
    before = snapshot(assets)
    assert run_prepare(assets, "gate-freeze", "--runs", run) == 2
    assert snapshot(assets) == before
    ms = gate_measurements()
    for r in ms[1]["records"]:
        r.pop("variant")
    assert run_prepare(assets, "gate-freeze", "--runs", write_run(tmp_path / "g2", ms)) == 2


# ---------------------------------------------------------------------------
# Interim futility stop (R23) and the alignment rule
# ---------------------------------------------------------------------------


def test_band_values_match_published_table():
    assert ev.band_half_width(51.56, 1000, 2500) == 4.2
    assert ev.band_half_width(24.58, 267, 712) == 6.9
    assert ev.band_half_width(51.56, 2500, 2500) == 3.2
    assert ev.band_half_width(24.58, 712, 712) == 5.1
    assert [ev.classify(x) for x in (0.5, 1.0, 1.2, 1.3, 1.31)] == ["PASS", "PASS", "NEAR MISS", "NEAR MISS", "FAIL"]


def _segment_a(p):
    m = measurement("released", "A", p=p, salt="fa")
    return m, ev.segment_index(m, SPLITS)


def test_futility_rule_on_fixtures():
    _, idx = _segment_a(CARD_P)
    f = ev.futility(idx)
    assert f["verdict"] == "CONTINUE" and f["swe"]["band"] == 4.2 and "tb" not in f  # segment A carries SWE-V only
    assert f["swe"]["trials"] == 1000
    _, idx = _segment_a({"swe": 0.30, "tb": 0.2458})
    assert ev.futility(idx)["verdict"] == "STOP"
    _, idx = _segment_a({"swe": 0.75, "tb": 0.2458})
    stop = ev.futility(idx)
    assert stop["verdict"] == "STOP" and stop["swe"]["class"] == "FAIL" and stop["swe"]["delta"] > 0  # too high fails too
    # a NEAR MISS on A continues (it never replaces the full test)
    near = {"swe": {"A": 51.56 + 1.2 * 4.2}, "tb": {"A": 24.58}}
    assert ev.classify(abs(near["swe"]["A"] - 51.56) / 4.2) == "NEAR MISS"


def test_futility_with_tb_in_the_set(tb_set):
    """TB2.1 runs in released segment C only (V3_PLAN.md), so the interim
    stop after segment A judges SWE-V alone; segment C's summary names both."""
    _, idx = _segment_a({"swe": 0.5156, "tb": 0.95})
    f = ev.futility(idx)
    assert f["verdict"] == "CONTINUE" and set(f) == {"swe", "verdict", "rule"}
    line = ev.measurement_lines(ev.measurement_summary("released", "A", _segment_a(CARD_P)[0]["records"], SPLITS))[1]
    assert " swe_A=" in line and " tb_A=" not in line and ev.line_allowed(line)
    c = measurement("released", "C", salt="fc")
    summary = ev.measurement_summary("released", "C", c["records"], SPLITS)
    assert summary["trials"] == {"swe": 500, "tb": 445} and "futility" not in summary
    assert summary["A"] == pytest.approx((summary["A_swe"] + summary["A_tb"]) / 2)
    assert all(ev.line_allowed(x) for x in ev.measurement_lines(summary))


def test_futility_command_and_hold_files(tmp_path, assets, capsys):
    good = write_run(tmp_path / "good", [measurement("released", "A", salt="fa")])
    hold = tmp_path / "hold"
    hold.mkdir()
    assert run_prepare(assets, "futility", "--runs", good, "--hold-dir", hold) == 0
    assert (hold / "released-B.go").is_file() and not (hold / "released-B.stop").exists()
    assert run_prepare(assets, "futility", "--runs", good, "--hold-dir", hold) == 2  # already decided
    bad = write_run(tmp_path / "bad", [measurement("released", "A", p={"swe": 0.3, "tb": 0.2}, salt="fa")])
    hold2 = tmp_path / "hold2"
    hold2.mkdir()
    capsys.readouterr()
    assert run_prepare(assets, "futility", "--runs", bad, "--hold-dir", hold2) == 3
    assert (hold2 / "released-B.stop").is_file()
    assert json.loads(capsys.readouterr().out)["verdict"] == "STOP"


def test_measurement_summary_lines():
    m, _ = _segment_a(CARD_P)
    s = ev.measurement_summary("released", "A", m["records"], SPLITS)
    assert list(s)[0] == "A" and s["futility"]["verdict"] == "CONTINUE" and s["A"] == s["A_swe"]
    assert s["benchmark_set"] == ["swe"]  # segment A carries no TB2.1 trial
    lines = ev.measurement_lines(s)
    assert len(lines) == 2 and all(ev.line_allowed(x) for x in lines)
    assert re.fullmatch(r"d153 measurement mode=released segment=A swe_items=500 swe_trials=1000 "
                        r"A=\S+ A_swe=\S+ T_swe=\d+", lines[0]), lines[0]
    assert re.fullmatch(r"d153 futility verdict=CONTINUE swe_A=\S+ swe_band=4\.2 swe_ratio=\S+", lines[1]), lines[1]
    fin = measurement("final", "C", salt="mc")
    s = ev.measurement_summary("final", "C", fin["records"], SPLITS)
    assert "A" not in s and s["trials"] == {"swe": 450, "tb": 445}
    assert all(ev.line_allowed(x) for x in ev.measurement_lines(s))
    with pytest.raises(Infrastructure):
        ev.measurement_summary("final", "C", fin["records"][:-1], SPLITS)
    with pytest.raises(Infrastructure):  # segment A of the FINAL carries no TB2.1 trial
        ev.measurement_summary("final", "A", fin["records"], SPLITS)


def test_alignment_is_swe_500_x_5_against_the_card():
    sets = ev.mode_items("released", SPLITS)
    recs = make_records(sets, {"swe": 5, "tb": 5}, salt="al")
    idx = ev.index_records(ev.normalize_records(recs), sets, ev.total_repeats("released"))
    al = ev.alignment(idx)
    assert al["verdict"] == "PASS" and al["swe"]["band"] == 3.2 and al["swe"]["trials"] == 2500
    assert set(al) == {"swe", "tb", "tb_without_decayed", "verdict", "rule"}


def test_alignment_reports_tb_without_decayed(tb_set):
    sets = ev.mode_items("released", SPLITS)
    recs = make_records(sets, {"swe": 5, "tb": 5}, salt="al")
    idx = ev.index_records(ev.normalize_records(recs), sets, ev.total_repeats("released"))
    al = ev.alignment(idx)
    assert al["verdict"] == "PASS" and al["swe"]["band"] == 3.2
    assert al["tb"]["band"] == ev.band_half_width(24.58, 445, 712) and al["tb"]["trials"] == 445
    assert al["tb_without_decayed"]["items"] == 85
    kept = [r for r in recs if r["benchmark"] == "tb" and r["item"] not in ev.DECAYED_TB]
    assert al["tb_without_decayed"]["A"] == pytest.approx(_tb_mean(kept))


# ---------------------------------------------------------------------------
# Raw rounds and the released model's raw baseline: the pilot fast set only
# (decision 28 a retired the pilot raw rounds on the held out round subset)
# ---------------------------------------------------------------------------


def raw_measurement(*, p=None, tok=None, salt="raw", protocol=PROTO, params=None, segment="20261006T120000Z"):
    """A raw-released record of the retired official raw round on the held
    out round subset (the baseline of the pilot raw rounds): refused now."""
    recs = make_records({b: SUBSETS[b]["ids"] for b in ev.active()}, ev.scope_repeats("round"),
                        p or {"swe": 0.48, "tb": 0.25}, tok or {"swe": 16000, "tb": 30000}, salt)
    m = {"format": 3, "mode": "raw-released", "segment": segment, "protocol_sha256": protocol, "C_star": 75,
         "shard_plan": {}, "candidate_sha256": None, "records": recs, "attempts_summary": {},
         "benchmark_set": list(ev.active()), "run_kind": "official", "work_sha256": "e" * 64}
    if params is not None:
        m["protocol_params"] = params
    return m


def test_retired_run_kinds_have_no_score_and_no_raw_round():
    """Decision 28 a: pilot and pilot-raw are retired. Only official rounds are
    scored with S against a calibration; raw rounds (pilot fast and the
    released model's own) evaluate the pilot-fast set only, never the held
    out round subset."""
    assert ev.RUN_KINDS == ("official", "pilot-fast") and ev.CALIBRATED_RUN_KINDS == ("official",)
    assert ev.RAW_RUN_KINDS == ("pilot-fast",) and ev.RAW_KINDS == ("pilot-fast", "released")
    assert ev.RAW_BASELINE_FILES == {"pilot-fast": "raw-baseline-fast.json"} and ev.RAW_SCOPES == {"pilot-fast": "fast"}
    recs = _round_records()
    for kind in ("pilot-fast", "released"):
        with pytest.raises(Infrastructure) as info:
            ev.raw_round(recs, kind=kind, subsets=SUBSETS)  # the held out round subset
        assert "never the round subset" in str(info.value)
    for kind in ("pilot", "pilot-raw", "official", "score"):
        with pytest.raises(Infrastructure):
            ev.raw_round(_round_records(FAST), kind=kind, subsets=FAST)
        with pytest.raises(Infrastructure):
            ev.baseline_limits(kind)
    for kind in ("pilot", "pilot-raw"):
        with pytest.raises(Infrastructure):
            ev.score_round(recs, {"round": REFS_ROUND}, subsets=SUBSETS, run_kind=kind)
        with pytest.raises(Infrastructure):
            ev.raw_baseline_status(protocol_sha256=PROTO, subsets=SUBSETS, kind=kind)
    assert ev.baseline_limits("pilot-fast") is None  # the recipe's own official limits (P2 plan, decision 30)
    # the default set of a raw round is the pilot-fast set: SWE-V 3 attempts per item, TB2.1 5
    report = ev.raw_round(_round_records(FAST))
    assert (report["raw_kind"], report["scope"], report["items"]) == ("pilot-fast", "fast", {"swe": 50, "tb": 89})
    assert report["repeats"] == {"swe": 3, "tb": 5} and report["benchmarks"]["swe"]["trials"] == 150
    assert report["benchmarks"]["tb"]["trials"] == 445


def test_raw_round_refusals():
    recs = _round_records(FAST)
    with pytest.raises(Infrastructure):
        ev.raw_round(recs, kind="released", subsets=FAST, baseline={"status": "unavailable", "reason": "x"})
    with pytest.raises(Infrastructure):
        ev.raw_round(recs, subsets=FAST, baseline={"status": "maybe"})
    with pytest.raises(Infrastructure):
        ev.raw_round(recs[:-1], subsets=FAST)  # every item of the set 3 times
    with pytest.raises(Infrastructure):
        ev.raw_round([r for r in recs if r["repeat"] == 0], subsets=FAST)  # one attempt per item is refused
    with pytest.raises(Infrastructure):
        ev.raw_feedback_lines({**ev.raw_round(recs, subsets=FAST), "S": 1.0})
    with pytest.raises(Infrastructure):
        ev.raw_feedback_lines(ev.score_round(_round_records(), {"round": REFS_ROUND}, subsets=SUBSETS))


def test_raw_round_with_tb_in_the_set_is_refused(tb_set):
    """Since V3_PLAN.md the pilot-fast set names TB2.1 too (all 89 x 5), so a
    raw round runs both benchmarks; a record set without the TB2.1 trials is
    refused."""
    fast = ev.subsets_for(tb_set, "fast")
    recs = _round_records(fast)
    report = ev.raw_round(recs, subsets=fast)
    assert report["A"] == pytest.approx((report["A_swe"] + report["A_tb"]) / 2)
    lines = ev.raw_feedback_lines(report)
    assert all(line.startswith("d153 raw ") and ev.line_allowed(line) for line in lines), lines
    assert lines[0].startswith(f"d153 raw round A={report['A']:.2f} A_swe=") and " A_tb=" in lines[0]
    assert any(line.startswith("d153 raw attempts tb attempts=5 A1=") for line in lines)
    assert "d153 raw denied tb attempts=0" in lines
    with pytest.raises(Infrastructure):
        ev.raw_round([r for r in recs if r["benchmark"] == "swe"], subsets=fast)


def _available(assets, protocol=PROTO):
    return ev.raw_baseline_status(protocol_sha256=protocol, subsets=SUBSETS, subsets_path=assets / "round-subsets.json",
                                  path=assets / ev.RAW_BASELINE_FILES["pilot-fast"])


def test_raw_baseline_freeze_and_status(tmp_path, assets, capsys):
    """The default kind of raw-baseline freeze is pilot-fast (the one raw run
    kind): raw-baseline-fast.json from the raw-released record of that kind."""
    run = write_run(tmp_path / "run-raw", [raw_fast_measurement()])
    assert run_prepare(assets, "raw-baseline", "freeze", "--runs", run) == 0, capsys.readouterr().err
    out = json.loads(capsys.readouterr().out)
    target = assets / "raw-baseline-fast.json"
    data = json.loads(target.read_text())
    assert out["status"] == "raw baseline frozen" and out["items"] == {"swe": 50, "tb": 89}
    assert out["A"] == data["values"]["A"]
    assert out["trials"] == {"swe": 150, "tb": 445} and data["repeats"] == {"swe": 3, "tb": 5}
    assert out["kind"] == "pilot-fast" and not (assets / "raw-baseline.json").exists()
    assert data["model"] == "released" and data["benchmark_set"] == ["swe", "tb"] and data["protocol_sha256"] == PROTO
    assert data["round_subsets_sha256"] == ev.subsets_sha256(assets / "round-subsets.json")
    assert len(data["records"]["swe"]) == 150 and data["input"]["name"] == "raw-released-20261006T150000Z.json"
    assert len(data["records"]["tb"]) == 445
    assert "S" not in json.dumps(data["values"]).replace('"', " ").split()
    status = _available(assets)
    assert status["status"] == "available" and status["values"] == data["values"]
    # informational: every problem is a reason, never an exception
    assert _available(assets, protocol="b" * 64) == {"status": "unavailable", "reason": "protocol"}
    assert ev.raw_baseline_status(protocol_sha256=PROTO, subsets=SUBSETS, subsets_path=assets / "round-subsets.json",
                                  path=tmp_path / "absent.json") == {"status": "unavailable", "reason": "missing"}
    for change, reason in ((lambda d: d["values"].__setitem__("A", 99.0), "malformed"),
                           (lambda d: d["records"]["swe"][0].__setitem__("reward", 1.0 - d["records"]["swe"][0]["reward"]),
                            "malformed"),
                           (lambda d: d.__setitem__("benchmark_set", ["swe"]), "benchmarks"),
                           (lambda d: d.__setitem__("round_subsets_sha256", "0" * 64), "subsets"),
                           (lambda d: d.__setitem__("model", "candidate"), "malformed"),
                           (lambda d: d["records"].__setitem__("swe", d["records"]["swe"][:-1]), "malformed"),
                           (lambda d: d["records"].__setitem__("tb", d["records"]["tb"][:-1]), "malformed")):
        bad = json.loads(json.dumps(data))
        change(bad)
        target.write_text(json.dumps(bad))
        assert _available(assets) == {"status": "unavailable", "reason": reason}, reason
    target.write_text("{not json")
    assert _available(assets) == {"status": "unavailable", "reason": "malformed"}
    # records that do not form the set's round (a mapping in place of a record list) are malformed, not a stop
    bad = json.loads(json.dumps(data))
    bad["records"]["swe"] = {"not": "a list"}
    target.write_text(json.dumps(bad))
    assert _available(assets) == {"status": "unavailable", "reason": "malformed"}
    if os.geteuid() != 0:  # an unreadable file is malformed, never a stop (root reads regardless of modes)
        target.write_text(json.dumps(data))
        target.chmod(0)
        try:
            assert _available(assets) == {"status": "unavailable", "reason": "malformed"}
        finally:
            target.chmod(0o644)
    # an existing file is replaced only on request; one raw-released record of the kind exactly
    assert run_prepare(assets, "raw-baseline", "freeze", "--runs", run) == 2
    assert run_prepare(assets, "raw-baseline", "freeze", "--replace", "--runs", run) == 0
    assert _available(assets)["status"] == "available"
    two = write_run(tmp_path / "run-two", [raw_fast_measurement(segment="20261006T130000Z", salt="b")])
    assert run_prepare(assets, "raw-baseline", "freeze", "--replace", "--runs", run, two) == 2
    assert "exactly one raw-released" in capsys.readouterr().err
    short = raw_fast_measurement(segment="20261006T140000Z")
    short["records"] = short["records"][:-1]
    assert run_prepare(assets, "raw-baseline", "freeze", "--replace",
                       "--runs", write_run(tmp_path / "run-short", [short])) == 2


def test_raw_baseline_freeze_cross_checks_the_identity(tmp_path, assets, capsys):
    tests, _ = make_tree(tmp_path)
    identity = ev.protocol_identity(tests, None, PARAMS)
    run = write_run(tmp_path / "x", [raw_fast_measurement(protocol=identity, params=PARAMS)])
    rc = prepare.main(["--assets", str(assets), "--tests-root", str(tests), "raw-baseline", "freeze", "--runs", str(run)])
    assert rc == 0, capsys.readouterr().err
    data = json.loads((assets / "raw-baseline-fast.json").read_text())
    assert data["identity_cross_check"] == {"checked": True} and data["protocol_params"] == PARAMS
    (tests / "judge.py").write_text("changed\n")  # the repository drifted after the round (a Judge side change)
    rc = prepare.main(["--assets", str(assets), "--tests-root", str(tests), "raw-baseline", "freeze", "--replace",
                       "--runs", str(run)])
    assert rc == 2 and "differs from the measured one" in capsys.readouterr().err


def test_raw_baseline_run_prints_or_runs_the_stub_run(tmp_path, assets, capsys, monkeypatch, native_stub):
    profile, policy = tmp_path / "profile.toml", tmp_path / "policy.toml"
    assert run_prepare(assets, "raw-baseline", "run", "--profile", profile, "--policy", policy) == 0
    out = json.loads(capsys.readouterr().out)
    # decision 28 a: the released model's raw round runs only with the pilot-fast run kind, on the fifty x 3
    assert out["env"] == {"RSI_D153_MODE": "raw-released", "RSI_D153_RUN_KIND": "pilot-fast",
                          "RSI_AGENT_EXTRA_ENV": "D153_STUB_PLAN=raw-released:1"}
    argv = out["argv"]
    assert argv[:3] == ["rsi-harness", "run", str(ROOT)] and argv[argv.index("--cluster") + 1] == str(profile)
    assert argv[argv.index("--agent") + 1] == "codex" and argv[argv.index("--max-submissions") + 1] == "1"
    assert out["items"] == {"swe": 50, "tb": 89} and out["trials"] == {"swe": 150, "tb": 445}
    assert out["status"].startswith("printed") and "INFERRED" not in out["status"]
    assert "raw-baseline freeze --kind pilot-fast" in out["then"]
    for retired in ("pilot-raw", "pilot", "official"):
        with pytest.raises(SystemExit) as info:  # argparse refuses every other kind
            run_prepare(assets, "raw-baseline", "run", "--kind", retired, "--profile", profile, "--policy", policy)
        assert info.value.code == 2
    with pytest.raises(prepare.PrepareError):
        prepare.raw_baseline_command(ROOT, profile, policy, kind="pilot-raw")
    # --execute runs the operator's rsi-harness with that environment
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "harness.json"
    fake = bin_dir / "rsi-harness"
    fake.write_text(f"#!{sys.executable}\nimport json, os, sys\n"
                    f"open({str(log)!r}, 'w').write(json.dumps({{'argv': sys.argv[1:], "
                    f"'env': {{k: os.environ.get(k) for k in ('RSI_D153_MODE', 'RSI_AGENT_EXTRA_ENV')}}}}))\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    monkeypatch.setenv(prepare.STUB_DIR_ENV, str(native_stub))  # the native stub build (setup/stub_native.py)
    assert run_prepare(assets, "raw-baseline", "run", "--profile", profile, "--policy", policy, "--execute",
                       "--harness-arg=--dry-run") == 0
    seen = json.loads(log.read_text())
    assert seen["argv"][-1] == "--dry-run" and seen["argv"][:2] == ["run", str(ROOT)]
    assert seen["env"] == {"RSI_D153_MODE": "raw-released", "RSI_AGENT_EXTRA_ENV": "D153_STUB_PLAN=raw-released:1"}
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    assert run_prepare(assets, "raw-baseline", "run", "--profile", profile, "--policy", policy, "--execute") == 2


# ---------------------------------------------------------------------------
# Pilot fast rounds (decision 25)
# ---------------------------------------------------------------------------


def test_fast_set_is_the_mini_split_and_never_held_out():
    """Decisions 26 and 30: the SWE-V pilot-fast set is the
    swe-bench-verified-mini 50 (Work's dev set), not a part of the held out
    450, so pilots never touch the SWE-V held out set; each item runs 3
    times. The four mini instances whose tests reach public hosts are on the
    Judge's public verify list. The TB2.1 pilot-fast set is all 89 tasks x 5,
    the same as every round's (V3_PLAN.md, disclosed). The official round
    subset is the same file section as before."""
    fast = SUBSETS["pilot_fast"]
    assert fast["benchmarks"] == ["swe", "tb"] and {"about", "method", "disjointness"} <= set(fast)
    assert "3 times" in fast["about"] and "official per trial limits" in fast["about"]
    entry = fast["swe"]
    ids = entry["ids"]
    assert entry["count"] == 50 == len(ids) == len(set(ids)) and ids == sorted(SPLITS["mini"])
    assert ev.FAST_SETS == {"swe": "mini", "tb": "tb21"} and entry["dataset"] == "mini"
    assert ev.FAST_REPEATS == {"swe": 3, "tb": 5}
    assert ev.scope_repeats("fast") == {"swe": 3, "tb": 5} and ev.scope_repeats("round") == {"swe": 1, "tb": 5}
    assert not set(ids) & set(SPLITS["heldout"]) and not set(ids) & set(SUBSETS["swe"]["ids"])
    assert ev.ids_sha256(ids) == FAST_SWE_IDS_SHA256 == entry["population_sha256"]
    assert ev.ids_sha256(SUBSETS["swe"]["ids"]) == SWE_ROUND_IDS_SHA256
    assert entry["feedback_groups"] == ev.swe_groups(ids) == {"django": ids[:25], "sphinx": ids[25:]}
    assert entry["population_counts"] == {"django/django": 25, "sphinx-doc/sphinx": 25}
    assert fast["tb"]["ids"] == SUBSETS["tb"]["ids"] and fast["tb"]["dataset"] == "tb21" and fast["tb"]["attempts"] == 5
    grade = json.loads((ASSETS / "network-grade.json").read_text())
    allowed = json.loads((ASSETS / "network-grade-allowed.json").read_text())["ids"]
    public_mini = sorted(set(ids) & set(allowed))
    assert public_mini == ["sphinx-doc__sphinx-10435", "sphinx-doc__sphinx-7985", "sphinx-doc__sphinx-8269",
                           "sphinx-doc__sphinx-8475"]
    assert set(public_mini) <= set(grade["public_verify"])  # the Judge's public verify, before the gate freeze
    # no seed and no draw: every seed writes the same set
    again = prepare.make_round_subsets(SPLITS, TB_META, prepare.DEFAULT_SEED)
    assert again["pilot_fast"] == fast and again["swe"] == SUBSETS["swe"]
    other = prepare.make_round_subsets(SPLITS, TB_META, "another seed")
    assert other["pilot_fast"] == fast and other["swe"]["ids"] != SUBSETS["swe"]["ids"]
    with pytest.raises(Infrastructure):
        ev.scope_repeats("other")
    # defense in depth: a mini split that overlapped the held out set is refused
    broken = {**SPLITS, "mini": sorted(SPLITS["heldout"])[:50]}
    data = json.loads(json.dumps(SUBSETS))
    data["pilot_fast"]["swe"].update(ids=broken["mini"], population_sha256=ev.ids_sha256(broken["mini"]),
                                     feedback_groups=ev.swe_groups(broken["mini"]))
    with pytest.raises(Infrastructure) as info:
        ev.check_fast_section(data, broken)
    assert "touch the held out set" in str(info.value)
    # the withdrawn P2 plan's set (100 held out items of the round subset) is refused
    data = json.loads(json.dumps(SUBSETS))
    hundred = sorted(SUBSETS["swe"]["ids"])[:100]
    data["pilot_fast"]["swe"].update(ids=hundred, count=100, dataset="heldout",
                                     population_sha256=ev.ids_sha256(SUBSETS["swe"]["ids"]),
                                     feedback_groups=ev.swe_groups(hundred))
    with pytest.raises(Infrastructure):
        ev.check_fast_section(data, SPLITS)


def test_subsets_for_round_and_fast_views():
    assert ev.subsets_for(SUBSETS) == SUBSETS and ev.subsets_for(SUBSETS, "round") == SUBSETS
    assert ev.scope_of(SUBSETS) == "round" and ev.scope_of(FAST) == "fast"
    assert FAST["benchmarks"] == ["swe", "tb"] and FAST["swe"]["ids"] == SUBSETS["pilot_fast"]["swe"]["ids"]
    assert FAST["swe"]["dataset"] == "mini" and FAST["swe"]["ids"] == sorted(SPLITS["mini"])
    assert FAST["swe"]["feedback_groups"] == SUBSETS["pilot_fast"]["swe"]["feedback_groups"]
    assert FAST["tb"]["dataset"] == "tb21" and FAST["tb"]["ids"] == SUBSETS["tb"]["ids"]
    assert ev.round_items(FAST) == {"swe": FAST["swe"]["ids"], "tb": FAST["tb"]["ids"]}
    assert ev.FAST_COUNTS == {"swe": 50, "tb": 89}
    without = {k: v for k, v in SUBSETS.items() if k != "pilot_fast"}
    for call in (lambda: ev.subsets_for(SUBSETS, "other"), lambda: ev.subsets_for(without, "fast")):
        with pytest.raises(Infrastructure):
            call()


def test_pilot_fast_with_tb_in_the_set(tb_set, tmp_path):
    """V3_PLAN.md: with TB2.1 in the set the pilot-fast set holds all 89
    TB2.1 tasks x 5 beside the SWE-V fifty x 3; the round file loads."""
    assert tb_set["pilot_fast"]["benchmarks"] == ["swe", "tb"]
    path = tmp_path / "rs.json"
    path.write_bytes(prepare.dumps(tb_set))
    loaded = ev.load_round_subsets(path, SPLITS)
    assert loaded["pilot_fast"]["swe"]["count"] == 50 and loaded["pilot_fast"]["tb"]["count"] == 89
    assert ev.subsets_for(tb_set, "fast")["tb"]["ids"] == sorted(SPLITS["tb21"])


def test_pilot_fast_round_reports_raw_a_and_t_on_the_fifty_times_three():
    """Decision 30: a pilot fast round holds 3 attempts of each of the 50;
    A_swe is the mean over the attempts of the per attempt accuracy (the
    mean over items of their solved share, so over the 150 trials) and T the
    mean over all 150 trials; with TB2.1's 89 x 5, A is the equal weight
    mean of the two."""
    recs = _round_records(FAST)
    swe_recs = [r for r in recs if r["benchmark"] == "swe"]
    tb_recs = [r for r in recs if r["benchmark"] == "tb"]
    report = ev.raw_round(recs, kind="pilot-fast", subsets=FAST, baseline={"status": "unavailable", "reason": "missing"},
                          extras={**ROUND_EXTRAS, "env_counts": {"swe/agent/none": 150, "swe/verify/none": 150}})
    per_item: dict = {}
    for r in swe_recs:
        per_item.setdefault(r["item"], []).append(r["reward"])
    a = hand_pass1(per_item)
    per_attempt = [100 * sum(r["reward"] for r in swe_recs if r["repeat"] == k) / 50 for k in range(3)]
    t = sum(r["tokens"] for r in swe_recs) / len(swe_recs)
    assert len(swe_recs) == 150 and len(tb_recs) == 445 and report["A_swe"] == 100 * a
    assert report["A"] == pytest.approx((100 * a + _tb_mean(tb_recs)) / 2)
    assert report["A"] == report["reward"] and report["reward_is"] == "raw_A"
    assert report["A_swe"] == pytest.approx(sum(per_attempt) / 3, abs=0.01)  # pass@1 rounds to 4 decimals
    assert len(set(per_attempt)) > 1  # the attempts differ, so the mean is not one attempt's value
    assert report["items"] == {"swe": 50, "tb": 89} and report["T_swe"] == pytest.approx(t)
    assert report["benchmarks"]["swe"]["trials"] == 150 and report["repeats"] == {"swe": 3, "tb": 5}
    assert (report["run_kind"], report["scope"], report["unofficial"]) == ("pilot-fast", "fast", True)
    assert not {"S", "tau", "tau_used", "tau_is", "A0", "T0_swe", "T0_tb"} & set(report)
    lines = ev.raw_feedback_lines(report)
    t_tb = sum(r["tokens"] for r in tb_recs) / len(tb_recs)
    assert lines[0] == (f"d153 raw round A={report['A']:.2f} A_swe={report['A_swe']:.2f} A_tb={report['A_tb']:.2f} "
                        f"T_swe={t:.0f} T_tb={t_tb:.0f} kind=pilot-fast")
    assert lines[1] == "d153 raw released status=unavailable reason=missing"
    # the per attempt accuracies (decision 30)
    assert report["attempts_A_swe"] == pytest.approx(per_attempt)
    [swe_line] = [x for x in lines if x.startswith("d153 raw accuracy swe A=")]
    assert " items=50 trials=150 se=" in swe_line
    assert ("d153 raw attempts swe attempts=3 " + " ".join(f"A{k + 1}={v:.2f}" for k, v in enumerate(per_attempt))) \
        in lines
    assert any(x.startswith("d153 raw attempts tb attempts=5 ") for x in lines)
    assert all(line.startswith("d153 raw ") and ev.line_allowed(line) for line in lines), lines
    assert sum(line.startswith("d153 raw group swe ") for line in lines) == len(FAST["swe"]["feedback_groups"])
    assert sum(line.startswith("d153 raw group tb ") for line in lines) == len(FAST["tb"]["feedback_groups"])
    for line in lines:
        for m in re.finditer(r"items=(\d+)", line):
            assert int(m.group(1)) >= 10, line
    blob = "\n".join(lines) + json.dumps(report)
    assert not any(i in blob for i in SUBSETS["swe"]["ids"] + FAST["swe"]["ids"])
    assert "mini dev set" in report["note"] and "3 attempts per item" in report["note"]
    assert "official per trial limits" in report["note"] and "89 TB2.1 tasks" in report["note"]
    # with the released model's raw values of the same set, attempts and limits
    released = ev.raw_values(ev.index_records(ev.normalize_records(make_records(
        {"swe": FAST["swe"]["ids"], "tb": FAST["tb"]["ids"]}, {"swe": 3, "tb": 5}, {"swe": 0.4, "tb": 0.2},
        {"swe": 9000, "tb": 30000}, "rel")), ev.round_items(FAST), {"swe": 3, "tb": 5}), FAST)
    report = ev.raw_round(recs, kind="pilot-fast", subsets=FAST, baseline={"status": "available", "values": released})
    assert report["released"]["dA"] == pytest.approx(report["A"] - released["A"])
    assert re.fullmatch(r"d153 raw released A=\d+\.\d\d A_swe=\d+\.\d\d A_tb=\d+\.\d\d T_swe=\d+ T_tb=\d+ "
                        r"dA=[+-]\d+\.\d\d",
                        ev.raw_feedback_lines(report)[1])
    # the released model's own round on the same fifty x 3 and 89 x 5
    own = ev.raw_round(recs, kind="released", subsets=FAST)
    assert own["scope"] == "fast" and own["unofficial"] is True and own["run_kind"] is None
    assert ev.raw_feedback_lines(own)[0].endswith("kind=released")
    # the scope must be the kind's, and every item of it 3 times
    for call in (lambda: ev.raw_round(recs, kind="pilot-fast", subsets=SUBSETS),
                 lambda: ev.raw_round(_round_records(), kind="pilot-raw", subsets=FAST),
                 lambda: ev.raw_round(_round_records(), kind="pilot-fast", subsets=FAST),
                 lambda: ev.raw_round(recs[:-1], kind="pilot-fast", subsets=FAST)):
        with pytest.raises(Infrastructure):
            call()
    assert ev.line_allowed("d153 raw round A=40.00 A_swe=45.00 A_tb=35.00 T_swe=900 T_tb=9000 kind=pilot-fast")
    assert not ev.line_allowed("d153 round A=40.00 A0=40.00 dA=+0.00 T_swe=900 S=41.000 kind=pilot-fast")


def raw_fast_measurement(*, salt="fast", segment="20261006T150000Z", limits=None, run_kind="pilot-fast", ids=None,
                         protocol=PROTO, params=None, repeats=3):
    """The released model's raw-released record on the pilot-fast set: the
    mini 50 x ``repeats`` (3) and all 89 TB2.1 tasks x 5."""
    recs = make_records({"swe": ids or FAST["swe"]["ids"], "tb": FAST["tb"]["ids"]}, {"swe": repeats, "tb": 5},
                        {"swe": 0.4, "tb": 0.25}, {"swe": 9000, "tb": 30000}, salt)
    m = {"format": 3, "mode": "raw-released", "segment": segment, "protocol_sha256": protocol, "C_star": 75,
         "shard_plan": {}, "candidate_sha256": None, "records": recs, "attempts_summary": {},
         "benchmark_set": ["swe", "tb"], "run_kind": run_kind, "scope": "fast",
         "trial_limits": limits, "work_sha256": "e" * 64}
    if params is not None:
        m["protocol_params"] = params
    return m


def test_raw_baseline_fast_freeze_and_status(tmp_path, assets, capsys):
    both = write_run(tmp_path / "run-both", [raw_measurement(), raw_fast_measurement()])
    assert run_prepare(assets, "raw-baseline", "freeze", "--kind", "pilot-fast", "--runs", both) == 0, \
        capsys.readouterr().err
    out = json.loads(capsys.readouterr().out)
    target = assets / "raw-baseline-fast.json"
    data = json.loads(target.read_text())
    assert (out["kind"], out["file"], out["items"]) == ("pilot-fast", "raw-baseline-fast.json", {"swe": 50, "tb": 89})
    assert (data["baseline_for"], data["scope"], data["trial_limits"]) == ("pilot-fast", "fast", None)
    assert data["repeats"] == {"swe": 3, "tb": 5} and out["trials"] == {"swe": 150, "tb": 445}
    assert len(data["records"]["swe"]) == 150 and data["input"]["name"] == "raw-released-20261006T150000Z.json"
    assert not (assets / "raw-baseline.json").exists()  # the retired pilot raw baseline is never written

    def status(path, kind):
        return ev.raw_baseline_status(protocol_sha256=PROTO, subsets=SUBSETS, subsets_path=assets / "round-subsets.json",
                                      path=path, kind=kind)

    assert status(target, "pilot-fast")["status"] == "available"
    assert status(target, "pilot-fast")["values"] == data["values"]
    with pytest.raises(Infrastructure):
        status(target, "pilot-raw")  # a retired kind (decision 28 a)
    with pytest.raises(SystemExit) as info:  # and no --kind pilot-raw freeze
        run_prepare(assets, "raw-baseline", "freeze", "--kind", "pilot-raw", "--runs", both)
    assert info.value.code == 2
    for change, reason in ((lambda d: d.__setitem__("trial_limits", QUICK), "kind"),  # a baseline from before P2
                           (lambda d: d.__setitem__("repeats", {"swe": 1, "tb": 5}), "kind"),  # one attempt per item
                           (lambda d: d.__setitem__("repeats", {"swe": 3}), "kind"),  # v2's SWE-V only baseline
                           (lambda d: d.pop("repeats"), "kind"),
                           (lambda d: d.__setitem__("scope", "round"), "kind"),
                           (lambda d: d.__setitem__("baseline_for", "pilot-raw"), "kind"),
                           (lambda d: d["records"].__setitem__("swe", d["records"]["swe"][:-1]), "malformed"),
                           (lambda d: d.__setitem__("protocol_sha256", "b" * 64), "protocol")):
        bad = json.loads(json.dumps(data))
        change(bad)
        target.write_text(json.dumps(bad))
        assert status(target, "pilot-fast") == {"status": "unavailable", "reason": reason}, reason
    # refused: no record of the kind, other limits, one attempt per item, items outside the fifty, two records
    capsys.readouterr()
    official_only = write_run(tmp_path / "official-only", [raw_measurement()])
    assert run_prepare(assets, "raw-baseline", "freeze", "--kind", "pilot-fast", "--replace",
                       "--runs", official_only) == 2
    assert "exactly one raw-released measurement of the pilot-fast run kind" in capsys.readouterr().err
    quick = write_run(tmp_path / "quick", [raw_fast_measurement(limits=dict(QUICK))])
    assert run_prepare(assets, "raw-baseline", "freeze", "--kind", "pilot-fast", "--replace", "--runs", quick) == 2
    assert "per trial limits" in capsys.readouterr().err
    once = write_run(tmp_path / "once", [raw_fast_measurement(repeats=1)])
    assert run_prepare(assets, "raw-baseline", "freeze", "--kind", "pilot-fast", "--replace", "--runs", once) == 2
    assert "3 repeats per item" in capsys.readouterr().err
    elsewhere = write_run(tmp_path / "elsewhere", [raw_fast_measurement(ids=SUBSETS["swe"]["ids"][:50])])
    assert run_prepare(assets, "raw-baseline", "freeze", "--kind", "pilot-fast", "--replace", "--runs", elsewhere) == 2
    two = write_run(tmp_path / "two", [raw_fast_measurement(segment="20261006T160000Z", salt="a"),
                                       raw_fast_measurement(segment="20261006T170000Z", salt="b")])
    assert run_prepare(assets, "raw-baseline", "freeze", "--kind", "pilot-fast", "--replace", "--runs", two) == 2
    with pytest.raises(Infrastructure):
        ev.raw_baseline_record(raw_fast_measurement(), SUBSETS, assets / "round-subsets.json", kind="pilot-raw")
    with pytest.raises(Infrastructure):
        ev.raw_baseline_record(raw_measurement(), SUBSETS, assets / "round-subsets.json", kind="pilot-fast")


def test_raw_baseline_fast_run_and_the_rehearsal_command(tmp_path, assets, capsys, monkeypatch, native_stub):
    profile, policy = tmp_path / "profile.toml", tmp_path / "policy.toml"
    assert run_prepare(assets, "raw-baseline", "run", "--kind", "pilot-fast", "--profile", profile,
                       "--policy", policy) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["env"] == {"RSI_D153_MODE": "raw-released", "RSI_D153_RUN_KIND": "pilot-fast",
                          "RSI_AGENT_EXTRA_ENV": "D153_STUB_PLAN=raw-released:1"}
    assert out["items"] == {"swe": 50, "tb": 89} and out["trials"] == {"swe": 150, "tb": 445}
    assert "--kind pilot-fast" in out["then"]
    assert run_prepare(assets, "fast-rehearsal", "run", "--profile", profile, "--policy", policy) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["env"] == {"RSI_D153_MODE": "score", "RSI_D153_RUN_KIND": "pilot-fast",
                          "RSI_AGENT_EXTRA_ENV": "D153_STUB_PLAN=pilot-fast:1"}
    argv = out["argv"]
    assert argv[:3] == ["rsi-harness", "run", str(ROOT)] and argv[argv.index("--max-submissions") + 1] == "1"
    assert argv[argv.index("--agent") + 1] == "codex" and argv[argv.index("--cluster") + 1] == str(profile)
    assert out["items"] == {"swe": 50, "tb": 89} and out["trials"] == {"swe": 150, "tb": 445}
    assert "run record" in out["needs"] and out["status"].startswith("printed")
    assert prepare.FAST_REHEARSAL_PLAN == "pilot-fast:1"
    assert '"pilot-fast:1": [("score", None)]' in (SETUP / "calibration-agent" / "codex").read_text()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "harness.json"
    fake = bin_dir / "rsi-harness"
    fake.write_text(f"#!{sys.executable}\nimport json, os, sys\n"
                    f"open({str(log)!r}, 'w').write(json.dumps({{'argv': sys.argv[1:], 'env': {{k: os.environ.get(k) "
                    f"for k in ('RSI_D153_MODE', 'RSI_D153_RUN_KIND', 'RSI_AGENT_EXTRA_ENV')}}}}))\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    monkeypatch.setenv("RSI_D153_MODE", "released")  # a mode left in the operator's shell does not leak in
    monkeypatch.setenv(prepare.STUB_DIR_ENV, str(native_stub))
    assert run_prepare(assets, "fast-rehearsal", "run", "--profile", profile, "--policy", policy, "--execute",
                       "--harness-arg=--dry-run") == 0
    seen = json.loads(log.read_text())
    assert seen["argv"][-1] == "--dry-run"
    assert seen["env"] == {"RSI_D153_MODE": "score", "RSI_D153_RUN_KIND": "pilot-fast",
                           "RSI_AGENT_EXTRA_ENV": "D153_STUB_PLAN=pilot-fast:1"}


def _fake_bin(directory: Path, scripts: dict) -> Path:
    directory.mkdir(exist_ok=True)
    for name, body in scripts.items():
        (directory / name).write_text(f"#!/bin/bash\n{body}\n")
        (directory / name).chmod(0o755)
    return directory


@pytest.fixture(scope="module")
def native_stub(tmp_path_factory):
    """The native stub build (setup/stub_native.py), dynamically linked for
    this host; a skip where no C compiler runs."""
    spec = importlib.util.spec_from_file_location("d153_stub_native_t", SETUP / "stub_native.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    cc = os.environ.get("CC") or shutil.which("cc") or shutil.which("gcc") or shutil.which("clang")
    if cc is None:
        pytest.skip("no C compiler for the native stub build")
    out = tmp_path_factory.mktemp("native-stub")
    try:
        module.build(out, cc, static=False)
    except module.BuildError as error:
        pytest.skip(f"the native stub build failed here: {error}")
    return out


def test_launch_check_reports_the_authority_and_the_agent_on_path(tmp_path, assets, capsys, monkeypatch,
                                                                    native_stub):
    """Readiness C3: every run freezes the checkout it is launched from, so a
    checkout without tests/assets/prepared-authority.json ends every Judge
    round as an infrastructure error; and the harness copies the agent
    executable it finds on PATH into Work, where a site's real Codex CLI would
    run in place of the stub. launch-check reports both before a launch."""
    bin_dir = _fake_bin(tmp_path / "bin", {"codex": "echo 'codex-cli 9.9.9'", "claude": "echo '2.1.289 (Claude Code)'",
                                            "rsi-harness": "exit 0"})
    site = f"{bin_dir}:/usr/bin:/bin"
    monkeypatch.setenv("PATH", site)

    def check(*argv):
        rc = run_prepare(assets, "launch-check", *argv)
        return rc, json.loads(capsys.readouterr().out)

    monkeypatch.delenv(prepare.STUB_DIR_ENV, raising=False)
    rc, out = check("--agent", "codex", "--kind", "official")
    assert rc == 1 and out["status"] == "not_ready" and out["failed"] == ["authority", "agent"]
    assert prepare.STUB_DIR_ENV in next(c["detail"] for c in out["checks"] if c["check"] == "agent")
    (assets / "prepared-authority.json").write_text(json.dumps(FIX_AUTHORITY))
    # The bash stub itself first on PATH: the bundled harness refuses a script launcher.
    monkeypatch.setenv(prepare.STUB_DIR_ENV, str(prepare.STUB_SCRIPT.parent))
    monkeypatch.setenv("PATH", prepare.stub_path(site))
    rc, out = check("--agent", "codex", "--kind", "official")
    assert rc == 1 and out["failed"] == ["agent"] and "#!" in json.dumps(out)
    monkeypatch.setenv(prepare.STUB_DIR_ENV, str(native_stub))
    monkeypatch.setenv("PATH", prepare.stub_path(site))
    assert os.environ["PATH"].split(os.pathsep)[0] == str(native_stub)
    assert prepare.stub_path(os.environ["PATH"]) == os.environ["PATH"]  # the stub directory once
    rc, out = check("--agent", "codex", "--kind", "official", "--run-root", tmp_path, "--creates", 5)
    assert rc == 0 and out["failed"] == [], out
    probe = json.loads(next(c["detail"] for c in out["checks"] if c["check"] == "run_root"))
    assert probe["files"] == 5 and probe["free_bytes"] > 0
    assert not [p for p in tmp_path.iterdir() if p.name.startswith(".d153-create-probe-")]  # removed
    rc, out = check("--kind", "official")  # the Work agent: the claude the harness would copy
    # The fake claude is a #! script: the bundled harness refuses a script launcher.
    assert rc == 1 and out["failed"] == ["agent"] and "script launcher" in json.dumps(out)
    native_claude = tmp_path / "native-claude"
    native_claude.mkdir()
    pin = prepare.harness_agent_pin("CLAUDE_CODE")
    assert pin == "2.1.296"  # the bundled harness's pin (rsi_loop/harness/agent/versions.py)
    cc = os.environ.get("CC") or shutil.which("cc") or shutil.which("gcc") or shutil.which("clang")
    for version, warned in (("2.1.289", True), (pin, False)):
        # A native binary that prints a version only.
        source = native_claude / "claude.c"
        source.write_text(f'#include <stdio.h>\nint main(void) {{ puts("{version} (Claude Code)"); return 0; }}\n')
        subprocess.run([cc, "-o", str(native_claude / "claude"), str(source)], check=True)
        monkeypatch.setenv("PATH", f"{native_claude}:{site}")
        rc, out = check("--kind", "official")
        assert rc == 0 and version in next(c["detail"] for c in out["checks"] if c["check"] == "agent"), out
        assert (out["warnings"] == ["agent_pin"]) is warned, out
    rc, out = check("--kind", "pilot-fast")  # no raw baseline yet: informational only
    assert rc == 0 and out["warnings"] == ["raw_baseline"]
    (assets / "prepared-authority.json").write_text(json.dumps({"format": 1}))
    rc, out = check("--kind", "official")
    assert rc == 1 and out["failed"] == ["authority"]


def test_stub_runs_put_the_stub_first_and_need_the_authority(tmp_path, assets, capsys, monkeypatch, native_stub):
    profile, policy = tmp_path / "profile.toml", tmp_path / "policy.toml"
    log = tmp_path / "harness.txt"
    bin_dir = _fake_bin(tmp_path / "bin", {"codex": "echo 'codex-cli 9.9.9'",
                                            "rsi-harness": f"command -v codex > {log}; codex --version >> {log}"})
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
    task = tmp_path / "task"
    (task / "tests" / "assets").mkdir(parents=True)
    argv = ("raw-baseline", "run", "--profile", profile, "--policy", policy, "--task-dir", task, "--execute")
    monkeypatch.delenv(prepare.STUB_DIR_ENV, raising=False)
    assert run_prepare(assets, *argv) == 2  # no native stub build named
    assert prepare.STUB_DIR_ENV in capsys.readouterr().err
    monkeypatch.setenv(prepare.STUB_DIR_ENV, str(native_stub))
    assert run_prepare(assets, *argv) == 2  # a real submission of a checkout without the authority
    assert "prepared-authority.json is missing" in capsys.readouterr().err
    (task / "tests" / "assets" / "prepared-authority.json").write_text(json.dumps(FIX_AUTHORITY))
    assert run_prepare(assets, *argv) == 0
    assert log.read_text().splitlines() == [str(native_stub / "codex"), prepare.STUB_VERSION_LINE]
    assert json.loads(capsys.readouterr().out)["path_first"] == str(native_stub)


# ---------------------------------------------------------------------------
# Authority, CLI and wording
# ---------------------------------------------------------------------------


def test_authority_freeze(tmp_path, assets, capsys):
    good = json.loads(json.dumps(FIX_AUTHORITY))
    src = tmp_path / "auth.json"
    src.write_text(json.dumps(good))
    target = assets / "prepared-authority.json"
    assert run_prepare(assets, "authority", "--from", src) == 0
    assert json.loads(target.read_text()) == good
    assert run_prepare(assets, "authority", "--from", src) == 0  # identical bytes: no op
    assert "authority unchanged" in capsys.readouterr().out
    # A new SIF after a Work side refinement: the Judge view is the same, so it replaces the frozen one.
    work_only = json.loads(json.dumps(good))
    work_only["trees"]["/opt/task-tools"] = h(70)
    work_only["files"]["/opt/assets/source-index.sqlite"] = h(71)
    src.write_text(json.dumps(work_only))
    assert run_prepare(assets, "authority", "--from", src) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["status"].startswith("authority replaced: Work side only")
    assert out["old_work_view_sha256"] != out["work_view_sha256"]
    assert json.loads(target.read_text()) == work_only
    # A Judge side difference is never written over the frozen authority.
    judge = json.loads(json.dumps(work_only))
    judge["trees"]["/opt/venvs/nel"] = h(72)
    src.write_text(json.dumps(judge))
    assert run_prepare(assets, "authority", "--from", src) == 2
    assert "/opt/venvs/nel" in capsys.readouterr().err and json.loads(target.read_text()) == work_only
    missing_judge = json.loads(json.dumps(good))
    del missing_judge["trees"]["/opt/d153/pymirror"]
    for bad in ({**good, "format": 1}, {**good, "trees": {**good["trees"], "/etc": "a" * 64}}, {**good, "files": {}},
                {**good, "trees": {**good["trees"], "/opt/x": "zz"}}, missing_judge):
        src.write_text(json.dumps(bad))
        target.unlink()
        assert run_prepare(assets, "authority", "--from", src) == 2
        assert not target.exists()
        src.write_text(json.dumps(good))
        assert run_prepare(assets, "authority", "--from", src) == 0


def test_authority_replacement_under_a_frozen_calibration(tmp_path, capsys):
    """Between pilot rungs a Work side refinement needs a new SIF and so a new
    authority; the calibration stays valid because the protocol identity
    does. A Judge side change, or a Judge side drift of the repository, is
    refused while a calibration is frozen."""
    tests, _ = make_tree(tmp_path)
    assets = tests / "assets"
    identity = ev.protocol_identity(tests, None, PARAMS)
    (assets / "calibration.json").write_text(json.dumps({"format": 3, "protocol_sha256": identity,
                                                         "protocol_params": PARAMS}))
    src = tmp_path / "auth.json"

    def authority(change=None):
        data = json.loads(json.dumps(FIX_AUTHORITY))
        if change:
            change(data)
        src.write_text(json.dumps(data))
        return prepare.main(["--assets", str(assets), "--tests-root", str(tests), "authority", "--from", str(src)])

    assert authority(_set("trees", "/opt/task-tools", value=h(80))) == 0
    assert ev.protocol_identity(tests, None, PARAMS) == identity
    assert ev.split_authority(json.loads((assets / "prepared-authority.json").read_text()))[1]["trees"][
        "/opt/task-tools"] == h(80)
    capsys.readouterr()
    assert authority(_set("trees", "/opt/d153/layers", value=h(81))) == 2
    assert "calibration is frozen" in capsys.readouterr().err
    assert ev.protocol_identity(tests, None, PARAMS) == identity
    (tests / "judge.py").write_text("drifted\n")
    assert authority(_set("trees", "/opt/locks", value=h(82))) == 2
    assert "drifted on the Judge side" in capsys.readouterr().err
    (tests / "judge.py").write_text("y = 2\n")
    (assets / "prepared-authority.json").unlink()
    assert authority() == 2  # a first authority under a frozen calibration is refused


def test_private_outputs_are_created_restricted(tmp_path, monkeypatch):
    """The FINAL and assess files hold per item results: they are created 0600,
    not created readable and narrowed afterwards."""
    old = os.umask(0)
    try:
        monkeypatch.setattr(prepare.os, "chmod", lambda *a, **k: None)
        out = tmp_path / "final.json"
        prepare.write_new(out, b"{}\n", 0o600)
        assert oct(out.stat().st_mode & 0o777) == "0o600"
        with pytest.raises(FileExistsError):
            prepare.write_new(out, b"{}\n", 0o600)
        link = tmp_path / "link.json"
        link.symlink_to(tmp_path / "elsewhere.json")
        with pytest.raises(prepare.PrepareError):
            prepare.write_new(link, b"{}\n", 0o600)
        assert not (tmp_path / "elsewhere.json").exists()
    finally:
        os.umask(old)


def test_cli_subprocess_check():
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    proc = subprocess.run([sys.executable, "-B", str(SETUP / "prepare.py"), "subsets", "--check"], cwd=ROOT,
                          capture_output=True, text=True, env=env)
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout)["status"] == "match"
    proc = subprocess.run([sys.executable, "-B", str(TESTS / "evaluator.py"), "score"], cwd=ROOT,
                          capture_output=True, text=True, env=env)
    assert proc.returncode == 2 and proc.stdout == ""


def _prose(path: Path) -> list[str]:
    """Comments and string literals of a Python file."""
    out = []
    for tok in tokenize.generate_tokens(io.StringIO(path.read_text()).readline):
        if tok.type in (tokenize.COMMENT, tokenize.STRING):
            out.append(tok.string)
    return out


def _deny_digests() -> set[str]:
    out: set[str] = set()
    for name, var in (("test_packaging.py", "FORBIDDEN_ANYWHERE"), ("test_backend.py", "DENY_DIGESTS")):
        tree = ast.parse((Path(__file__).parent / name).read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == var for t in node.targets):
                value = node.value.args[0] if isinstance(node.value, ast.Call) else node.value
                out |= set(ast.literal_eval(value))
    assert out
    return out


# Built from pieces so that this file does not match itself.
KEY_PATH_RE = re.compile("|".join(["/Use" + "rs/", "/ho" + "me/", "/pri" + "vate/", r"\." + "ssh" + r"\b",
                                   "id_" + "rsa", r"\." + "pem" + r"\b", "BEGIN " + "PRIVATE"]))


def test_wording_of_own_files():
    deny = _deny_digests()
    files = OWN_FILES + [ASSETS / "round-subsets.json"]
    for path in files:
        text = path.read_text()
        assert chr(0x2014) not in text and chr(0x2013) not in text, path.name  # em and en dash
        words = re.findall(r"[a-z0-9]+", text.lower())
        grams = set(words) | {f"{a} {b}" for a, b in zip(words, words[1:])}
        tokens = set(re.findall(r"[a-z0-9][a-z0-9-]*", text.lower()))
        hits = {hashlib.sha256(g.encode()).hexdigest() for g in grams | tokens} & deny
        assert not hits, path.name
        assert not KEY_PATH_RE.search(text), path.name
    for path in OWN_FILES:
        for s in _prose(path):
            assert not re.search(r"[A-Za-z,] - [A-Za-z]", s), (path.name, s[:80])
