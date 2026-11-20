"""Offline tests of setup/gate_record.py, the one writer of the version 3
launch guard's gate records (V3_PLAN.md WP-v3-2 to WP-v3-7 and WP-v3-10).

Run from the task root: ``python -m pytest setup/tests/test_gate_record.py``.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "setup"))

import gate_record  # noqa: E402

CLEAN = {"branch": "v3-rl", "commit": "0" * 40, "task_tree": "1" * 40, "clean": True}
NOW = datetime(2026, 11, 4, 8, 0, 0, tzinfo=UTC)


def e2b_facts(foreign_running: int = 200, work: int | None = None, **override) -> dict:
    """Facts with an ``e2b_team.py size`` report for a team of 500 with ``foreign_running`` foreign sandboxes."""
    work = gate_record.e2b_team.committed_work() if work is None else work
    report = {"mode": "size", "measured_utc": "2026-11-07T12:00:00Z", "host": "pod",
              **gate_record.e2b_team.size(foreign_running, limit=500, work=work),
              "load_measured_utc": "2026-11-07T11:59:00Z"}
    report.update(override)
    return {"e2b": {"sizing": report, "team_limit_source": "test"}}


FITS = e2b_facts()


@pytest.fixture
def site(tmp_path, monkeypatch):
    gates = tmp_path / "v3-gates"
    gates.mkdir()
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    monkeypatch.setattr(gate_record, "repo_state", lambda root=None: dict(CLEAN))
    return gates, evidence


def reports(evidence: Path, work_package: str, **override) -> dict[str, Path]:
    out = {}
    folder = evidence / work_package
    folder.mkdir(exist_ok=True)
    for check in gate_record.REQUIRED[work_package]:
        report = {"ok": True, "measured_utc": "2026-11-04T07:00:00Z", "host": "mac-mini", "summary": check}
        report.update(override.get(check, {}))
        path = folder / f"{check}.json"
        path.write_text(json.dumps(report))
        out[check] = path
    return out


def test_a_complete_set_writes_one_read_only_record_that_verifies(site):
    gates, evidence = site
    checks = reports(evidence, "WP-v3-10")
    record = gate_record.build_record("WP-v3-10", checks, evidence, operator="op", host="mac-mini", now=NOW)
    target = gate_record.write_record(record, gates, evidence)
    assert target == gates / "WP-v3-10.json" and sorted(os.listdir(gates)) == ["WP-v3-10.json"]
    assert stat.S_IMODE(target.stat().st_mode) == 0o444
    written = json.loads(target.read_text())
    assert written == record and written["recorded_kst"] == "2026-11-04T17:00:00+09:00"
    assert [c["id"] for c in written["checks"]] == list(gate_record.REQUIRED["WP-v3-10"])
    assert written["checks"][0]["evidence"] == "WP-v3-10/offline_tests.json"
    assert written["checks"][0]["evidence_sha256"] == hashlib.sha256(checks["offline_tests"].read_bytes()).hexdigest()
    assert written["harness"]["commit"].startswith("ede1e7c")
    assert gate_record.verify_dir(gates, evidence)["ok"]
    # records are not rewritten by accident
    with pytest.raises(gate_record.GateError, match="exists"):
        gate_record.write_record(record, gates, evidence)
    gate_record.write_record(record, gates, evidence, replace=True)
    # a changed evidence file or a tampered record no longer verifies
    checks["census"].write_text(json.dumps({"ok": True, "changed": 1}))
    assert any("census: evidence" in p for p in gate_record.verify_dir(gates, evidence)["problems"])
    tampered = dict(written, operator="someone")
    assert "record_sha256 differs from the record" in gate_record.verify_record(tampered)


def test_missing_failed_extra_and_outside_reports_are_refused(site, tmp_path):
    gates, evidence = site
    checks = reports(evidence, "WP-v3-10")
    with pytest.raises(gate_record.GateError, match="no passing report for \\['dry_run'\\]"):
        gate_record.build_record("WP-v3-10", {k: v for k, v in checks.items() if k != "dry_run"}, evidence)
    failed = reports(evidence, "WP-v3-10", census={"ok": False})
    with pytest.raises(gate_record.GateError, match="census: report .* did not pass"):
        gate_record.build_record("WP-v3-10", failed, evidence)
    with pytest.raises(gate_record.GateError, match="census: report verdict 'egress_open'"):
        gate_record.build_record("WP-v3-10", reports(evidence, "WP-v3-10", census={"verdict": "egress_open"}),
                                 evidence)
    deviated = reports(evidence, "WP-v3-10", census={"verdict": "pass_with_deviation"})
    with pytest.raises(gate_record.GateError, match="pass_with_deviation"):
        gate_record.build_record("WP-v3-10", deviated, evidence)
    with pytest.raises(gate_record.GateError, match="not required"):
        gate_record.build_record("WP-v3-10", dict(checks, keymode=checks["census"]), evidence)
    outside = tmp_path / "elsewhere.json"
    outside.write_text(json.dumps({"ok": True}))
    with pytest.raises(gate_record.GateError, match="outside the evidence root"):
        gate_record.build_record("WP-v3-10", dict(checks, census=outside), evidence)
    for wp in ("WP-v3-3", "WP-v3-8", "WP-v3-1"):
        with pytest.raises(gate_record.GateError):
            gate_record.build_record(wp, {}, evidence)


def test_a_changed_evidence_file_named_by_a_report_is_refused(site):
    gates, evidence = site
    log = evidence / "WP-v3-10" / "pytest.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text("2176 passed\n")
    good = {"evidence_files": [{"path": "pytest.log", "sha256": hashlib.sha256(log.read_bytes()).hexdigest()}]}
    checks = reports(evidence, "WP-v3-10", offline_tests=good)
    record = gate_record.build_record("WP-v3-10", checks, evidence)
    assert record["checks"][0]["evidence_files"] == [{"path": "WP-v3-10/pytest.log",
                                                      "sha256": good["evidence_files"][0]["sha256"]}]
    log.write_text("2175 passed, 1 failed\n")
    with pytest.raises(gate_record.GateError, match="changed"):
        gate_record.build_record("WP-v3-10", checks, evidence)


def test_the_gates_directory_holds_only_records_and_no_evidence(site):
    gates, evidence = site
    record = gate_record.build_record("WP-v3-10", reports(evidence, "WP-v3-10"), evidence)
    (gates / "notes.txt").write_text("x")
    with pytest.raises(gate_record.GateError, match="not records"):
        gate_record.write_record(record, gates, evidence)
    (gates / "notes.txt").unlink()
    (gates / "wp-v3-10.json").write_text("{}")  # another spelling
    with pytest.raises(gate_record.GateError, match="not records"):
        gate_record.write_record(record, gates, evidence)
    assert gate_record.verify_dir(gates)["problems"] == ["wp-v3-10.json: not a record name"]
    (gates / "wp-v3-10.json").unlink()
    with pytest.raises(gate_record.GateError, match="inside the gates directory"):
        gate_record.write_record(record, gates, gates / "evidence")
    with pytest.raises(gate_record.GateError, match="no gates directory"):
        gate_record.write_record(record, gates / "missing", evidence)


def test_a_failed_write_leaves_no_entry_the_guard_could_count(site, monkeypatch):
    gates, evidence = site
    record = gate_record.build_record("WP-v3-10", reports(evidence, "WP-v3-10"), evidence)

    def full_disk(fd):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(gate_record.os, "fsync", full_disk)
    with pytest.raises(OSError, match="No space"):
        gate_record.write_record(record, gates, evidence)
    assert os.listdir(gates) == []


def test_a_dirty_tree_and_secret_like_facts_are_refused(site, monkeypatch):
    gates, evidence = site
    checks = reports(evidence, "WP-v3-10")
    with pytest.raises(gate_record.GateError, match="named like secrets"):
        gate_record.build_record("WP-v3-10", checks, evidence, facts={"daytona": {"api_key": "x"}})
    monkeypatch.undo()
    calls = []

    def git(*args, cwd=None):
        calls.append(args)
        return " M task.toml" if args[0] == "status" else "abc"

    monkeypatch.setattr(gate_record, "git", git)
    with pytest.raises(gate_record.GateError, match="tracked changes"):
        gate_record.build_record("WP-v3-10", checks, evidence)


WP7_E2B = ("keymode", "kill_delete", "timeout_kill", "template_build", "template_count",
           "recover_ledger_function", "capacity_provider_capacity", "capacity_wait_d153nel",
           "egress_block_all_cluster", "harness_live_test",
           "user_group_none", "survey_589", "fit_disk_swe", "fit_disk_tb21", "cpu_count_exec_paths",
           "registries_mirror_ghcr", "image_gate_pull", "reap_count_zero", "allowlist_static", "e2b_sizing",
           "pause_counts", "lifetime_24h", "offline_tests")


def test_wp_v3_7_needs_every_e2b_check_and_a_team_sizing_that_fits(site):
    gates, evidence = site
    ids = gate_record.REQUIRED["WP-v3-7"]
    assert ids == WP7_E2B and len(set(ids)) == len(ids) == 23
    assert not {"kill_forced_stop", "fit_10gib_swe", "fit_10gib_tb21", "team_isolation", "egress_block_all_macmini",
                "recover_cli_cluster", "cleanup_cli_cluster"} & set(ids)
    checks = reports(evidence, "WP-v3-7")
    record = gate_record.build_record("WP-v3-7", checks, evidence, facts=FITS, now=NOW)
    assert record["sizing"]["ok"] and record["sizing"]["fits"] and record["sizing"]["work_committed"] == 80
    assert record["sizing"] == FITS["e2b"]["sizing"]
    assert record["title"] == "Operator policy and the E2B gates"
    assert set(record["inputs_sha256"]) >= {"operator-policy.daytona.toml", "task.toml", "setup/image-users.json"}
    gate_record.write_record(record, gates, evidence)
    assert gate_record.verify_dir(gates, evidence)["ok"]


def test_wp_v3_7_reads_the_sizing_report_from_its_path(site, tmp_path):
    _, evidence = site
    path = tmp_path / "e2b-sizing.json"
    path.write_text(json.dumps(FITS["e2b"]["sizing"]))
    record = gate_record.build_record("WP-v3-7", reports(evidence, "WP-v3-7"), evidence,
                                      facts={"e2b": {"sizing": str(path)}}, now=NOW)
    assert record["sizing"] == FITS["e2b"]["sizing"]
    with pytest.raises(gate_record.GateError, match="unreadable"):
        gate_record.build_record("WP-v3-7", reports(evidence, "WP-v3-7"), evidence,
                                 facts={"e2b": {"sizing": str(tmp_path / "missing.json")}})


def test_wp_v3_7_refuses_a_sizing_that_does_not_fit_or_sizes_another_work_cap(site):
    _, evidence = site
    checks = reports(evidence, "WP-v3-7")
    crowded = e2b_facts(foreign_running=400)  # the measured 2026-11-07 load: headroom 100 for a peak of 184
    assert crowded["e2b"]["sizing"]["fits"] is False
    with pytest.raises(gate_record.GateError, match="does not fit"):
        gate_record.build_record("WP-v3-7", checks, evidence, facts=crowded)
    with pytest.raises(gate_record.GateError, match="the policy commits 80"):
        gate_record.build_record("WP-v3-7", checks, evidence, facts=e2b_facts(work=60))
    # A hand edited report (fits claimed for a load that does not fit) is not e2b_team.size's.
    with pytest.raises(gate_record.GateError, match=r"differs from e2b_team.size .*fits"):
        gate_record.build_record("WP-v3-7", checks, evidence, facts=e2b_facts(foreign_running=400, fits=True))
    with pytest.raises(gate_record.GateError, match="does not fit"):
        gate_record.build_record("WP-v3-7", checks, evidence, facts=e2b_facts(ok=False))
    for facts in ({}, {"e2b": {}}, {"daytona": {"quota": {"vcpu": 672, "memory_gib": 1344, "disk_gib": 1680}}},
                  {"e2b": {"sizing": {"mode": "load"}}}):
        with pytest.raises(gate_record.GateError, match="e2b.sizing"):
            gate_record.build_record("WP-v3-7", checks, evidence, facts=facts)
    with pytest.raises(gate_record.GateError, match="not a report of e2b_team.py size"):
        gate_record.build_record("WP-v3-7", checks, evidence, facts={"e2b": {"sizing": {"fits": True}}})


def test_wp_v3_3_to_6_name_issue_17s_live_checks_without_a_provider(site):
    gates, evidence = site
    assert gate_record.REQUIRED["WP-v3-3"][:4] == ("broker_trial", "relay_in_sandbox", "exec_cpu_max",
                                                   "exec_default_env")
    assert "route_generate_chain" in gate_record.REQUIRED["WP-v3-4"]
    assert "capacity_refusal_in_phase" in gate_record.REQUIRED["WP-v3-5"]
    assert gate_record.REQUIRED["WP-v3-6"] == ("check_only_submission", "offline_tests")
    for wp in ("WP-v3-3", "WP-v3-4", "WP-v3-5", "WP-v3-6"):
        ids = gate_record.REQUIRED[wp]
        assert ids[-1] == "offline_tests" and len(set(ids)) == len(ids)
        assert not any(provider in i for i in ids for provider in ("daytona", "e2b"))
        record = gate_record.build_record(wp, reports(evidence, wp), evidence, now=NOW)
        assert [c["id"] for c in record["checks"]] == list(ids)
        gate_record.write_record(record, gates, evidence)
    assert gate_record.verify_dir(gates, evidence)["ok"]


def test_cli_write_verify_and_required(site, capsys):
    gates, evidence = site
    checks = reports(evidence, "WP-v3-10")
    args = ["write", "--work-package", "WP-v3-10", "--gates-dir", str(gates), "--evidence-root", str(evidence)]
    args += [f"--check={k}={v}" for k, v in checks.items()]
    assert gate_record.main(args) == 0
    assert json.loads(capsys.readouterr().out.strip())["checks"] == 4
    assert gate_record.main(["verify", "--gates-dir", str(gates), "--evidence-root", str(evidence)]) == 0
    assert gate_record.main(args) == 1  # exists
    assert gate_record.main(["required", "WP-v3-7"]) == 0
    assert gate_record.main(["write", "--work-package", "WP-v3-10", "--gates-dir", str(gates), "--evidence-root",
                             str(evidence), "--check", "nonsense"]) == 1
