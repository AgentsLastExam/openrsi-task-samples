#!/usr/bin/env python3
"""Write and verify the version 3 launch guard's gate records (V3_PLAN.md,
WP-v3-2 to WP-v3-7 and WP-v3-10), from passing check reports only.

The launch guard (``task.toml``, ``[[metadata.rsi_harness.assets]]`` at
``/opt/assets/d153-v3-gates``, ``min_entries = 6``) only counts the entries
of the operator's gates directory, which the profile binds read only to the
Judge. So anything placed there would open it: this tool is the one writer.
It writes exactly one file per work package, named ``WP-v3-N.json`` (N in 2
to 7, or 10), mode 0444, atomically, and refuses

* a work package outside that set, or a gates directory holding any other
  entry (an evidence file, a draft, a second spelling);
* an evidence root inside the gates directory (evidence lives outside it,
  on operator storage);
* a required check of the package (``REQUIRED``) without a report, a report
  whose ``ok`` is not true, a report outside the evidence root, or an
  evidence file a report names whose sha256 differs;
* a repository with tracked changes (the record names the commit it
  passed at), or facts that carry a key named like a secret;
* for WP-v3-7 (on E2B since decision D9 of 2026-11-07), an E2B sizing
  that does not fit: the facts' ``e2b.sizing`` is a report of
  ``e2b_team.py size`` (the object, or the path of its ``--report`` file);
  it must fit (``fits`` and ``ok`` true), its ``work_committed`` must be the
  committed Work cap of ``operator-policy.daytona.toml`` and ``task.toml``,
  and its numbers must be what ``e2b_team.size`` gives for its load and
  limit. That report goes into the record as its ``sizing``.

A check report is any JSON object a d153 tool writes with a top level
``ok`` (``e2b_live_checks.py``, ``e2b_team.py count``,
``daytona_egress.py``, ``daytona_reap.py count``,
``daytona_live_checks.py``, ``image_survey.py``, a pytest summary written
by the operator). Optional keys it may carry: ``measured_utc``, ``host``,
``summary``, ``verdict`` and ``evidence_files`` (``[{"path", "sha256"}]``,
paths relative to the report), which are checked and recorded.

Record schema (format 1, canonical JSON with sorted keys):

    {"format": 1, "kind": "d153-v3-gate-record", "work_package": "WP-v3-N",
     "title": TEXT, "recorded_utc": ISO, "recorded_kst": ISO+09:00, "operator": NAME,
     "repo": {"branch", "commit", "clean": true, "task_tree"},
     "harness": {"commit", "tree_sha256"},
     "inputs_sha256": {PATH: SHA256},
     "checks": [{"id", "verdict", "host", "measured_utc", "evidence", "evidence_sha256", "summary",
                 "evidence_files": [{"path", "sha256"}]}],
     "facts": {...}, "sizing": {...} (WP-v3-7 only),
     "evidence_root": PATH, "record_sha256": SHA256 of the record without this key}

``required`` lists the check ids a package needs; WP-v3-3 to WP-v3-6 have
none planned yet, so their records cannot be written until their live
checks are planned and added here.

  python setup/gate_record.py write --work-package WP-v3-7 --gates-dir DIR --evidence-root DIR \\
      --check ID=REPORT [--check ...] [--facts FILE] [--operator NAME] [--host HOST] [--replace]
  python setup/gate_record.py verify --gates-dir DIR [--evidence-root DIR]
  python setup/gate_record.py required WP-v3-N

Exit status: 0 written or verified; 1 refused; 2 bad input.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import socket
import subprocess
import sys
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import e2b_team  # noqa: E402

TASK_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = TASK_ROOT.parent
FORMAT = 1
KIND = "d153-v3-gate-record"
NAME = re.compile(r"^WP-v3-(?:[2-7]|10)\.json$")
KST = timezone(timedelta(hours=9))
SECRET_KEY = re.compile(r"token|password|passwd|secret|api_?key|credential", re.IGNORECASE)
CHECK_ID = re.compile(r"^[a-z0-9][a-z0-9_]{0,63}$")

TITLES = {
    "WP-v3-2": "Work image with the RL stack, built and GPU checked",
    "WP-v3-3": "Work's broker backed Harbor environment and the Pi relay",
    "WP-v3-4": "Environment route",
    "WP-v3-5": "Judge with the Terminal-Bench 2.1 phase",
    "WP-v3-6": "Candidate gate",
    "WP-v3-7": "Operator policy and the E2B gates",
    "WP-v3-10": "Post run audit",
}
# The check ids each record needs (V3_PLAN.md rows; the WP-v3-7 list is the
# plan's gate record of 2026-11-04 moved to E2B by decision D9 of 2026-11-07:
# kill_forced_stop dropped for timeout_kill, fit_10gib_* now fit_disk_*, and
# e2b_sizing, pause_counts, lifetime_24h and template_count added; the
# operator waived team_isolation, egress_block_all_macmini,
# recover_cli_cluster and cleanup_cli_cluster on 2026-11-08 (issue 17: the
# pod's egress probe and recover function stand for the other two hosts);
# WP-v3-3 to WP-v3-6 are issue 17's live checks, named without a
# sandbox provider). An empty tuple: not planned yet.
REQUIRED: dict[str, tuple[str, ...]] = {
    "WP-v3-2": ("rl_lock", "self_test", "gpu_check1", "gpu_check2", "gpu_smoke", "first_use_jit",
                "loopback_probe", "official_self_test", "authority", "offline_tests"),
    "WP-v3-3": ("broker_trial", "relay_in_sandbox", "exec_cpu_max", "exec_default_env", "offline_tests"),
    "WP-v3-4": ("route_generate_chain", "image_build_push_gate", "restart_cleanup_ledgers", "tmax_build_canary",
                "offline_tests"),
    "WP-v3-5": ("gate_tb21", "tb21_smoke", "pi_session_log", "proxy_evidence", "relay_session_mode",
                "capacity_refusal_in_phase", "offline_tests"),
    "WP-v3-6": ("check_only_submission", "offline_tests"),
    "WP-v3-7": ("keymode", "kill_delete", "timeout_kill", "template_build", "template_count",
                "recover_ledger_function", "capacity_provider_capacity", "capacity_wait_d153nel",
                "egress_block_all_cluster", "harness_live_test", "user_group_none", "survey_589", "fit_disk_swe",
                "fit_disk_tb21", "cpu_count_exec_paths", "registries_mirror_ghcr", "image_gate_pull",
                "reap_count_zero", "allowlist_static", "e2b_sizing", "pause_counts", "lifetime_24h",
                "offline_tests"),
    "WP-v3-10": ("offline_tests", "static_check", "census", "dry_run"),
}
# Files whose sha256 each record carries (relative to the task root).
INPUTS: dict[str, tuple[str, ...]] = {
    "WP-v3-7": ("operator-policy.daytona.toml", "task.toml", "instruction.md", "tests/assets/images.json",
                "setup/image-users.json"),
}
DEFAULT_INPUTS = ("task.toml", "instruction.md")


class GateError(RuntimeError):
    pass


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def canonical(value) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def seal(record: dict) -> dict:
    body = {k: v for k, v in record.items() if k != "record_sha256"}
    return body | {"record_sha256": hashlib.sha256(canonical(body)).hexdigest()}


def inside(path: Path, root: Path) -> bool:
    path, root = path.resolve(), root.resolve()
    return path == root or root in path.parents


def git(*args: str, cwd: Path = REPO_ROOT) -> str:
    proc = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, timeout=60)
    if proc.returncode != 0:
        raise GateError(f"git {' '.join(args)}: {proc.stderr.strip()[:200]}")
    return proc.stdout.strip()


def repo_state(root: Path = REPO_ROOT) -> dict:
    tracked = git("status", "--porcelain", "--untracked-files=no", cwd=root)
    state = {"branch": git("rev-parse", "--abbrev-ref", "HEAD", cwd=root),
             "commit": git("rev-parse", "HEAD", cwd=root),
             "task_tree": git("rev-parse", f"HEAD:{TASK_ROOT.name}", cwd=root),
             "clean": not tracked}
    if tracked:
        raise GateError("the repository has tracked changes; a record names the commit its checks passed at:\n"
                        + tracked[:600])
    return state


def secret_keys(value, where: str = "facts") -> list[str]:
    found = []
    if isinstance(value, dict):
        for key, item in value.items():
            if SECRET_KEY.search(str(key)):
                found.append(f"{where}.{key}")
            found += secret_keys(item, f"{where}.{key}")
    elif isinstance(value, list):
        for n, item in enumerate(value):
            found += secret_keys(item, f"{where}[{n}]")
    return found


def check_gates_dir(gates: Path) -> list[str]:
    """Entries of the gates directory that are not a record name."""
    if not gates.is_dir():
        raise GateError(f"{gates}: no gates directory (the operator creates it)")
    return sorted(entry.name for entry in gates.iterdir() if not NAME.match(entry.name))


def check_entry(check_id: str, report_path: Path, evidence_root: Path, host: str) -> dict:
    if not CHECK_ID.match(check_id):
        raise GateError(f"bad check id {check_id!r}")
    report_path = Path(report_path)
    if not inside(report_path, evidence_root):
        raise GateError(f"{check_id}: report {report_path} is outside the evidence root {evidence_root}")
    try:
        report = json.loads(report_path.read_text())
    except (OSError, ValueError) as error:
        raise GateError(f"{check_id}: report {report_path} is unreadable ({type(error).__name__})") from None
    if not isinstance(report, dict) or report.get("ok") is not True:
        raise GateError(f"{check_id}: report {report_path} did not pass (ok is not true)")
    if report.get("verdict") not in (None, "pass", "blocked", "ok"):
        raise GateError(f"{check_id}: report verdict {report.get('verdict')!r}")
    files = []
    for item in report.get("evidence_files") or ():
        path = (report_path.parent / str(item.get("path", ""))).resolve()
        if not inside(path, evidence_root) or not path.is_file():
            raise GateError(f"{check_id}: evidence file {item.get('path')!r} is missing or outside the root")
        if sha256_file(path) != item.get("sha256"):
            raise GateError(f"{check_id}: evidence file {item.get('path')!r} changed (sha256 differs)")
        files.append({"path": path.relative_to(evidence_root.resolve()).as_posix(), "sha256": item["sha256"]})
    measured = report.get("measured_utc") or datetime.fromtimestamp(report_path.stat().st_mtime, UTC).isoformat(
        timespec="seconds").replace("+00:00", "Z")
    return {"id": check_id, "verdict": report.get("verdict") or "pass", "host": str(report.get("host") or host),
            "measured_utc": measured, "summary": str(report.get("summary") or "")[:500],
            "evidence": report_path.resolve().relative_to(evidence_root.resolve()).as_posix(),
            "evidence_sha256": sha256_file(report_path), "evidence_files": files}


# The keys of an ``e2b_team.size`` report that must match a recomputation from its own load and limit.
SIZE_KEYS = ("team_limit", "foreign_running", "headroom", "work_committed", "judge", "probes", "route",
             "peak_sandboxes", "fits", "work_max", "others_fit", "short_by")


def wp7_sizing(facts: dict) -> dict:
    stated = (facts.get("e2b") or {}).get("sizing") if isinstance(facts.get("e2b"), dict) else None
    if isinstance(stated, str) and stated:
        try:
            stated = json.loads(Path(stated).read_text())
        except (OSError, ValueError) as error:
            raise GateError(f"WP-v3-7: e2b.sizing {stated} unreadable ({type(error).__name__})") from None
    if not isinstance(stated, dict) or stated.get("mode", "size") != "size":
        raise GateError("WP-v3-7 facts must state e2b.sizing, a report of e2b_team.py size (or its path)")
    report = dict(stated)
    try:
        expected = e2b_team.size(int(report["foreign_running"]), limit=int(report["team_limit"]),
                                 work=int(report["work_committed"]))
    except (KeyError, TypeError, ValueError):
        raise GateError("WP-v3-7: e2b.sizing is not a report of e2b_team.py size") from None
    differ = [k for k in SIZE_KEYS if report.get(k) != expected[k]]
    if differ:
        raise GateError(f"WP-v3-7: e2b.sizing differs from e2b_team.size for its load and limit in {differ}")
    work = e2b_team.committed_work()
    if report["work_committed"] != work:
        raise GateError(f"WP-v3-7: e2b.sizing sized Work at {report['work_committed']} sandboxes, "
                        f"the policy commits {work}")
    if report.get("fits") is not True or report.get("ok") is not True:
        raise GateError("e2b_team.py size does not fit the team: " + json.dumps(report, sort_keys=True))
    return report


def build_record(work_package: str, checks: dict[str, Path], evidence_root: Path, *, facts: dict | None = None,
                 operator: str = "", host: str = "", repo: dict | None = None,
                 now: datetime | None = None) -> dict:
    if work_package not in REQUIRED:
        raise GateError(f"unknown work package {work_package!r}; records exist for {sorted(REQUIRED)}")
    required = REQUIRED[work_package]
    if not required:
        raise GateError(f"{work_package}: its checks are not planned yet (REQUIRED is empty), so no record")
    missing = [c for c in required if c not in checks]
    if missing:
        raise GateError(f"{work_package}: no passing report for {missing}")
    extra = sorted(set(checks) - set(required))
    if extra:
        raise GateError(f"{work_package}: checks {extra} are not required by this package")
    facts = dict(facts or {})
    leaked = secret_keys(facts)
    if leaked:
        raise GateError(f"facts carry keys named like secrets: {leaked[:5]}")
    entries = [check_entry(c, checks[c], evidence_root, host or socket.gethostname()) for c in required]
    now = now or datetime.now(UTC)
    pin = json.loads((TASK_ROOT / "tests" / "assets" / "harness-pin.json").read_text())
    record = {
        "format": FORMAT, "kind": KIND, "work_package": work_package, "title": TITLES[work_package],
        "recorded_utc": now.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "recorded_kst": now.astimezone(KST).isoformat(timespec="seconds"),
        "operator": operator or os.environ.get("USER", ""),
        "repo": repo if repo is not None else repo_state(),
        "harness": {"commit": pin["commit"], "tree_sha256": pin["tree_sha256"]},
        "inputs_sha256": {rel: sha256_file(TASK_ROOT / rel) for rel in INPUTS.get(work_package, DEFAULT_INPUTS)},
        "checks": entries, "facts": facts, "evidence_root": str(evidence_root),
    }
    if work_package == "WP-v3-7":
        record["sizing"] = wp7_sizing(facts)
    return seal(record)


def write_record(record: dict, gates: Path, evidence_root: Path, *, replace: bool = False) -> Path:
    gates = Path(gates)
    if inside(evidence_root, gates):
        raise GateError(f"the evidence root {evidence_root} is inside the gates directory {gates}")
    stray = check_gates_dir(gates)
    if stray:
        raise GateError(f"{gates} holds entries that are not records (the guard counts every entry): {stray[:5]}")
    target = gates / f"{record['work_package']}.json"
    if target.exists() and not replace:
        raise GateError(f"{target} exists (pass --replace to record the package again)")
    if verify_record(record):
        raise GateError("the record does not verify: " + "; ".join(verify_record(record)))
    # The temporary file is an entry the guard would count: it never outlives a failed write.
    tmp = gates / f".{target.name}.{os.getpid()}.tmp"
    data = json.dumps(record, indent=1, sort_keys=True).encode() + b"\n"
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.write(fd, data)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.chmod(tmp, 0o444)
        os.replace(tmp, target)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    dir_fd = os.open(gates, os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)
    return target


def verify_record(record: dict, evidence_root: Path | None = None) -> list[str]:
    problems = []
    if not isinstance(record, dict) or record.get("format") != FORMAT or record.get("kind") != KIND:
        return ["not a format 1 d153 v3 gate record"]
    if seal(record)["record_sha256"] != record.get("record_sha256"):
        problems.append("record_sha256 differs from the record")
    wp = record.get("work_package")
    if wp not in REQUIRED or not REQUIRED[wp]:
        return problems + [f"work package {wp!r} has no planned checks"]
    ids = [c.get("id") for c in record.get("checks") or ()]
    if ids != list(REQUIRED[wp]):
        problems.append(f"checks {ids} are not exactly the required {list(REQUIRED[wp])}")
    if any(c.get("verdict") not in ("pass", "blocked", "ok") for c in record.get("checks") or ()):
        problems.append("a check did not pass")
    if not (record.get("repo") or {}).get("clean"):
        problems.append("the repository was not clean")
    if wp == "WP-v3-7" and not (record.get("sizing") or {}).get("ok"):
        problems.append("the E2B sizing does not fit")
    if evidence_root is not None:
        for check in record.get("checks") or ():
            for rel, digest in [(check.get("evidence"), check.get("evidence_sha256"))] + [
                    (f.get("path"), f.get("sha256")) for f in check.get("evidence_files") or ()]:
                path = Path(evidence_root) / str(rel)
                if not path.is_file() or sha256_file(path) != digest:
                    problems.append(f"{check.get('id')}: evidence {rel} is missing or changed")
    return problems


def verify_dir(gates: Path, evidence_root: Path | None = None) -> dict:
    stray = check_gates_dir(gates)
    records = {}
    problems = [f"{name}: not a record name" for name in stray]
    for path in sorted(Path(gates).iterdir()):
        if path.name in stray:
            continue
        mode = path.stat().st_mode & 0o777
        if mode != 0o444:
            problems.append(f"{path.name}: mode {mode:o}, expected 444")
        try:
            record = json.loads(path.read_text())
        except (OSError, ValueError) as error:
            problems.append(f"{path.name}: unreadable ({type(error).__name__})")
            continue
        if record.get("work_package") != path.name[:-len(".json")]:
            problems.append(f"{path.name}: names {record.get('work_package')!r}")
        root = evidence_root if evidence_root is not None else (
            Path(record["evidence_root"]) if Path(str(record.get("evidence_root"))).is_dir() else None)
        problems += [f"{path.name}: {p}" for p in verify_record(record, root)]
        records[path.name] = record.get("recorded_utc")
    return {"records": records, "entries": len(records) + len(stray), "problems": problems, "ok": not problems}


def parse_checks(items: list[str]) -> dict[str, Path]:
    checks: dict[str, Path] = {}
    for item in items:
        check_id, sep, path = item.partition("=")
        if not sep or not path:
            raise GateError(f"--check takes ID=REPORT, not {item!r}")
        if check_id in checks:
            raise GateError(f"--check {check_id} given twice")
        checks[check_id] = Path(path)
    return checks


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="mode", required=True)
    write = sub.add_parser("write")
    write.add_argument("--work-package", required=True)
    write.add_argument("--gates-dir", type=Path, required=True)
    write.add_argument("--evidence-root", type=Path, required=True)
    write.add_argument("--check", action="append", default=[], help="ID=REPORT; repeatable")
    write.add_argument("--facts", type=Path)
    write.add_argument("--operator", default="")
    write.add_argument("--host", default="")
    write.add_argument("--replace", action="store_true")
    verify = sub.add_parser("verify")
    verify.add_argument("--gates-dir", type=Path, required=True)
    verify.add_argument("--evidence-root", type=Path)
    required = sub.add_parser("required")
    required.add_argument("work_package")
    args = parser.parse_args(argv)
    try:
        if args.mode == "required":
            if args.work_package not in REQUIRED:
                raise GateError(f"unknown work package {args.work_package!r}")
            print(json.dumps({"work_package": args.work_package, "required": list(REQUIRED[args.work_package])}))
            return 0
        if args.mode == "verify":
            report = verify_dir(args.gates_dir, args.evidence_root)
            print(json.dumps(report, sort_keys=True))
            return 0 if report["ok"] else 1
        facts = json.loads(args.facts.read_text()) if args.facts else {}
        if not isinstance(facts, dict):
            raise GateError("--facts must hold a JSON object")
        record = build_record(args.work_package, parse_checks(args.check), args.evidence_root.resolve(),
                              facts=facts, operator=args.operator, host=args.host)
        target = write_record(record, args.gates_dir, args.evidence_root.resolve(), replace=args.replace)
    except GateError as error:
        print(f"gate_record: {error}", file=sys.stderr)
        return 1
    except (OSError, ValueError) as error:
        print(f"gate_record: {error}", file=sys.stderr)
        return 2
    print(json.dumps({"written": str(target), "record_sha256": record["record_sha256"],
                      "checks": len(record["checks"])}, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
