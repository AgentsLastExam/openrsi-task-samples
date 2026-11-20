"""Tests of setup/static_check.py (work package 18).

Run from the task root: `python -m pytest setup/tests/test_static.py`.
Standard library and pytest only, offline. One module fixture runs the
whole static check on this checkout in a subprocess (about 25 s); the other
tests drive the check functions on planted inputs, so every rule is shown
to catch what it should and to pass what it should.
"""

from __future__ import annotations

import ast
import base64
import gzip
import hashlib
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
REPO = ROOT.parent
SCRIPT = ROOT / "setup" / "static_check.py"


def _load():
    before = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        spec = importlib.util.spec_from_file_location("d153_static_check_under_test", SCRIPT)
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = before
    return module


sc = _load()
TP = sc.TP

# Findings in files of other work packages that the static check may report
# on this tree, as exact problem lines. None are open.
OPEN_ELSEWHERE: set[tuple[str, str]] = set()


def _bytecode_dirs() -> set[str]:
    found = set()
    for dirpath, dirnames, _ in os.walk(REPO):
        rel = Path(dirpath).relative_to(REPO).as_posix()
        if rel.startswith((".git", "RSI-Harness")) or "/.ruff_cache" in "/" + rel:
            dirnames[:] = []
        elif Path(dirpath).name == "__pycache__":
            found.add(rel)
    return found


@pytest.fixture(scope="module")
def report():
    before = _bytecode_dirs()
    proc = subprocess.run(
        [sys.executable, "-B", str(SCRIPT), "--json", "--allow-untracked-bytecode"],
        capture_output=True, text=True, cwd=REPO, timeout=1800,
        env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1"),
    )
    assert proc.stdout, proc.stderr
    data = json.loads(proc.stdout)
    data["returncode"] = proc.returncode
    data["new_bytecode"] = sorted(_bytecode_dirs() - before)
    return data


def _failing(report) -> set[tuple[str, str]]:
    return {(check, problem) for check, problems in report["checks"].items() for problem in problems}


# The checkout itself


def test_every_check_ran_and_only_the_known_findings_fail(report):
    assert sorted(report["checks"]) == sorted(sc.CHECKS)
    unexpected = _failing(report) - OPEN_ELSEWHERE
    assert not unexpected, json.dumps({c: p for c, p in report["checks"].items() if p}, indent=1)
    assert report["status"] == ("PASS" if not _failing(report) else "FAIL")
    assert report["returncode"] == (0 if report["status"] == "PASS" else 1)
    assert report["file_list"] in ("git", "walk")


@pytest.mark.parametrize("check", list(sc.CHECKS))
def test_check_passes_on_this_tree(report, check):
    problems = [p for p in report["checks"][check] if (check, p) not in OPEN_ELSEWHERE]
    assert problems == []


def test_warnings_concern_verbatim_records_or_missing_tools_only(report):
    for check, warnings in report["warnings"].items():
        for warning in warnings:
            if check in ("names", "hosts"):
                assert warning.startswith(sc.RECORDS), warning
            else:
                assert "not available" in warning or "not on PATH" in warning, warning


def test_the_run_leaves_no_bytecode(report):
    assert report["new_bytecode"] == []


def test_cli_text_output_and_list(capsys):
    assert sc.main(["--only", "copies", "--only", "harness"]) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[:2] == ["PASS copies", "PASS harness"]
    summary = json.loads(out[-1])
    assert summary["status"] == "PASS" and summary["checks"] == 2
    assert sc.main(["--list"]) == 0
    listed = capsys.readouterr().out
    for name in sc.CHECKS:
        assert f"\n{name}: " in "\n" + listed
    for phrase in ("byte copies", "verbatim records", "name scan exceptions", "allowed hosts"):
        assert phrase in listed


def test_a_crashing_check_is_a_failure(monkeypatch):
    def boom(ctx):
        raise RuntimeError("planted")

    monkeypatch.setitem(sc.CHECKS, "boom", boom)
    result = sc.run({"boom"})
    assert result["status"] == "FAIL"
    assert result["checks"] == {"boom": ["check crashed: RuntimeError: planted"]}


# Deny list


def _deny_sets() -> dict[str, set[str]]:
    """Every deny list of the other work package tests, read from their source."""
    tests = ROOT / "setup" / "tests"
    wanted = {("test_packaging.py", "FORBIDDEN_ANYWHERE"), ("test_backend.py", "DENY_DIGESTS"),
              ("test_build.py", "DENY_DIGESTS"), ("test_integrity.py", "BANNED_SHA256"), ("test_mirror.py", "FORBIDDEN")}
    out = {}
    for name, variable in sorted(wanted):
        for node in ast.walk(ast.parse((tests / name).read_text())):
            if isinstance(node, ast.Assign) and any(getattr(t, "id", None) == variable for t in node.targets):
                value = node.value.args[0] if isinstance(node.value, ast.Call) else node.value
                out[f"{name}:{variable}"] = {e.value for e in value.elts}
    for node in ast.walk(ast.parse((tests / "test_layers.py").read_text())):  # a set inside a test
        if isinstance(node, ast.Set):
            values = {e.value for e in node.elts if isinstance(e, ast.Constant) and isinstance(e.value, str)
                      and re.fullmatch(r"[0-9a-f]{64}", e.value)}
            if len(values) >= 5:
                out["test_layers.py"] = values
    return out


def test_deny_list_covers_every_work_package_list():
    sets = _deny_sets()
    assert len(sets) == 6 and all(len(v) >= 8 for v in sets.values())
    path_word = hashlib.sha256(b"gpfs").hexdigest()  # a file system name; the site path rule covers it
    union = set().union(*sets.values()) - {path_word}
    assert union <= sc.DENY_SHA256, sorted(union - sc.DENY_SHA256)
    assert path_word not in sc.DENY_SHA256
    assert sc.SITE_RE.search("/" + "gpfs" + "/scratch/someone")
    assert len(sc.DENY_SHA256 - union) == 4  # the 4 pairs about a request and a team
    assert all(re.fullmatch(r"[0-9a-f]{64}", d) for d in sc.DENY_SHA256)


def _plant(monkeypatch, *words):
    planted = {hashlib.sha256(w.encode()).hexdigest() for w in words}
    monkeypatch.setattr(sc, "DENY_SHA256", frozenset(planted))
    return planted


def test_name_tokens_catch_words_pairs_and_names(monkeypatch):
    _plant(monkeypatch, "zqxw", "plover quux", "zqxv", "h9_9z", "h9_9z.77gb", "zq_m1", "bq")
    assert sc.name_hits("a Zqxw b")
    assert sc.name_hits("so PLOVER\nquux")
    assert not sc.name_hits("ploverquux zqx w")
    assert sc.name_hits("partition aa-zqxv-bb.")
    assert sc.name_hits("--gres=gpu:h9_9z.77gb:1")
    assert sc.name_hits("dir /data/zq_m1/run")
    assert sc.name_hits("ends with zq_m1.")
    assert not sc.name_hits('os.environ["ZQ_M1_SITE"] and key.startswith("ZQ_M1_")')
    # a backslash escape is a space: a regular expression word boundary does
    # not glue its letter to the word, while an escaped newline still splits
    assert not sc.name_hits(r'"\\bq[1-9]" and "\bq[1-9]"')
    assert sc.name_hits(r'"text\nBq item"')


def test_scan_text_allows_the_namespace_only_in_the_four_pinned_files():
    ref = json.loads((ROOT / "tests/assets/images.json").read_text())["qemu-startup"]["ref"]
    namespace = re.match(r"ghcr\.io/([^/]+)/", ref).group(1)
    assert hashlib.sha256(namespace.encode()).hexdigest() == sc.NAMESPACE_SHA256
    text = f'"ref": "{ref}"\nrepositories ghcr.io/{namespace}/qemu-alpine-ssh'
    assert sc.name_hits(text), "the namespace spells a deny listed name"
    for name in sc.NAMESPACE_FILES:
        assert not sc.name_hits(sc.scan_text(name, text)), name
    assert sc.name_hits(sc.scan_text(TP + "README.md", text))
    other = "ghcr.io/someone-else/qemu-startup"
    assert sc.scan_text(sc.NAMESPACE_FILES[0], other) == other
    assert len(sc.NAMESPACE_FILES) == 4


def test_layers_json_scan_leaves_out_cpython_file_names_only():
    doc = {"tasks": {"x": [
        {"path": "/root/py/share/terminfo/k/zz+acs", "link": "Zz+term", "mode": 511},
        {"path": "/root/py/lib/python3.13/idlelib/" + "CRED" + "ITS.txt", "sha256": "0" * 64},
        {"path": "/root/py/lib/python3.13/config-3.13/Setup" + ".local"},
        {"path": "/root/py/bin/python3", "link": "python3.13"},
    ]}}
    reduced = json.loads(sc.scan_text(sc.LAYERS_JSON, json.dumps(doc)))["tasks"]["x"]
    assert [e.get("path") for e in reduced] == ["", "", "", "/root/py/bin/python3"]
    assert reduced[0]["link"] == "" and reduced[3]["link"] == "python3.13" and reduced[1]["sha256"] == "0" * 64
    assert sc.scan_text(TP + "other.json", json.dumps(doc)) == json.dumps(doc)


def test_web_replay_recordings_are_scanned_without_bodies_and_header_values():
    doc = {"about": "replay", "exchanges": [{"method": "GET", "url": "https://www.sphinx-doc.org/x",
                                             "responses": [{"headers": [["Set-Cookie", "zzSECRETzz"]],
                                                            "body_b64": "QUJD"}]}]}
    text = sc.scan_text(sc.WEB_REPLAY_DIR + "sphinx-doc__sphinx-1.json", json.dumps(doc))
    assert "GET https://www.sphinx-doc.org/x" in text and "Set-Cookie" in text
    assert "zzSECRETzz" not in text and "QUJD" not in text
    assert sc.scan_text(sc.WEB_REPLAY_DIR + "index.json", json.dumps(doc)) == json.dumps(doc)


# Hosts, site paths and secrets


def test_host_scan_rules():
    def hosts(text, name=TP + "x.py"):
        return sc.host_problems(name, text)

    assert hosts("pip from https://files.pythonhosted.org/packages/x and huggingface.co") == []
    assert hosts("gw.invalid, a.b.example.com, x.test, files.example, localhost") == []
    assert hosts("dataset harbor://swebench-verified@1.0 and http://127.0.0.1:8080/simple") == []
    assert hosts(r"re.compile(r'files\.pythonhosted\.org')") == []
    unknown = "login" + "01." + "zqcorp" + ".edu"
    assert hosts(f"ssh {unknown}") == [f"host name {unknown}"]
    vendor = "api." + "zqvendor" + ".io"  # built in pieces: this file is scanned too
    assert hosts(f"https://{vendor}/v1") == [f"host name {vendor}"]
    attribute = "self" + ".app"
    assert hosts(f"x = {attribute}") == [f"host name {attribute}"]
    assert hosts(f"x = {attribute}", TP + "environment/web-replay/webreplayd.py") == []


def test_site_path_and_secret_rules():
    flagged = [
        "/" + "gpfs" + "/proj/x", "/" + "mmfs1" + "/home", "/" + "Users" + "/someone/x",
        "/" + "home" + "/someone/.cache", "~/." + "ssh" + "/id_" + "ed25519",
        "e2b" + "_" + "0123456789abcdef" * 2 + "01234567",
        "sk-ant" + "-oat01-" + "A" * 48, "hf" + "_" + "a" * 34, "gh" + "p_" + "b" * 36,
        "-----BEGIN " + "OPENSSH " + "PRIVATE " + "KEY-----",
    ]
    for text in flagged:
        assert sc.SITE_RE.search(text), text
    for text in ("/home/agent/.cache", "the gpfs file system", "sk-ant" + "-oat01-fake-token",
                 "BEGIN RSA PRIVATE KEY in a test assertion", "~/.ssh/x", "/" + "gpfs" + "|/lustre"):
        assert not sc.SITE_RE.search(text), text


# Dashes and prose


@pytest.mark.parametrize("line, found", [
    ("a " + chr(0x2014) + " b", ["em or en dash"]),
    ("a" + chr(0x2013) + "b", ["em or en dash"]),
    ("word - word", ["hyphen used as a dash"]),
    ("x -- y", ["hyphen used as a dash"]),
    ("foo--bar", ["doubled hyphen"]),
    ("ends with -", ["trailing hyphen"]),
    ("- item", ["hyphen list marker"]),
    ("the n - 1 items", []),
    ("(1 - p) here", []),
    ("range 0 to k - 1,", []),
    ("| --- | :---: |", []),
    ("---", []),
    ("-- section ------------", []),
    ("read-only, pass@1, 2026-10-05, --flag value", []),
])
def test_dash_rules(line, found):
    assert sc.dash_problems(line) == found


def test_prose_extraction():
    md = ("<!-- canary -- x -->\nprose one\n```\ncode - here\n```\nuse `a - b` and ``c -- d``\n"
          "| a | b |\n|---|---|\n- item\n")
    lines = [line for _, line in sc.prose_of("x/README.md", md)]
    assert "prose one" in lines and not any("code" in x for x in lines)
    assert [p for x in lines for p in sc.dash_problems(x)] == ["hyphen list marker"]
    py = ('"""Module doc with ``a - b`` code."""\n'
          'X = "a - b"  # comment - here\n'
          'def f():\n    """Doc - here."""\n    return "y - z"\n')
    found = [p for _, x in sc.prose_of("x/m.py", py) for p in sc.dash_problems(x)]
    assert found == ["hyphen used as a dash", "hyphen used as a dash"]
    toml = '# note - here\nkey = "value - here"\nother = 1\n'
    assert len([p for _, x in sc.prose_of("x/a.toml", toml) for p in sc.dash_problems(x)]) == 2
    js = json.dumps({"about": "this - that", "n": 1, "list": ["c -- d"], "math": "n - 1"})
    assert len([p for _, x in sc.prose_of("x/a.json", js) for p in sc.dash_problems(x)]) == 2
    assert sc.prose_of("x/verify.lock", js) == sc.prose_of("x/a.json", js)
    sh = "#!/bin/bash\n# step - one\necho a - b\n"
    assert [x for _, x in sc.prose_of("x/run.sh", sh)] == [" step - one"]
    assert sc.prose_of("x/data.jsonl", '{"a": "b - c"}\n') == []


# Copies


def test_copies_find_changed_missing_and_mode_differences(tmp_path):
    for one, two in sc.COPIES + sc.EXTRA_EQUAL:
        for rel in (one, two):
            src, dst = ROOT / rel, tmp_path / rel
            if src.is_dir():
                shutil.copytree(src, dst, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
            else:
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
    assert sc.check_copies(None, tmp_path) == []
    pins = tmp_path / "tests/d153nel/pins.py"
    pins.write_bytes(pins.read_bytes() + b"\n")
    (tmp_path / "tests/d153nel/relay/frames.py").unlink()
    policy = tmp_path / "tests/assets/data-policy.json"
    policy.chmod(0o755)
    problems = sc.check_copies(None, tmp_path)
    assert any(p.endswith("tests/d153nel/pins.py: the copies differ") for p in problems)
    assert "tests/d153nel/relay/frames.py: missing (the other copy has it)" in problems
    assert any("data-policy.json: execute bits differ" in p for p in problems)
    (tmp_path / "tests/d153nel/__pycache__").mkdir()
    (tmp_path / "tests/d153nel/__pycache__/x.cpython-312.pyc").write_bytes(b"\0")
    assert len(sc.check_copies(None, tmp_path)) == len(problems)  # bytecode is the bytecode check's


def test_the_work_backend_names_the_judge_backend_it_extends(tmp_path):
    """Decision 38: environment/tools/d153nel/backend.py differs from the Judge's copy and is checked by its
    JUDGE_BACKEND_SHA256 pin instead of byte equality; every other file of the two copies stays byte equal."""
    for one, two in sc.COPIES[:1]:
        for rel in (one, two):
            shutil.copytree(ROOT / rel, tmp_path / rel, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    work, judge = (tmp_path / rel for rel in sc.WORK_BACKEND)
    assert work.read_bytes() != judge.read_bytes()
    assert sc.compare_work_backend(tmp_path) == []
    assert sc.compare_trees(tmp_path / sc.COPIES[0][0], tmp_path / sc.COPIES[0][1], sc.COPIES[0],
                            frozenset({"backend.py"})) == []
    judge.write_bytes(judge.read_bytes() + b"# a Judge change\n")
    problems = sc.compare_work_backend(tmp_path)
    assert len(problems) == 1 and "take the Judge change over into the Work copy" in problems[0]
    text = work.read_text()
    work.write_text(text.replace("JUDGE_BACKEND_SHA256 = ", "JUDGE_BACKEND = "))
    assert sc.compare_work_backend(tmp_path) == [f"{sc.WORK_BACKEND[0]}: no single JUDGE_BACKEND_SHA256 line"]
    work.write_text(text)
    work.chmod(0o755)
    assert sc.compare_work_backend(tmp_path)[0].endswith("execute bits differ")
    judge.unlink()
    assert sc.compare_work_backend(tmp_path)[0].endswith("missing or a symbolic link")


# Harness hashing


def test_git_tree_helper_matches_git_on_a_known_tree():
    # ids written by `git add -A; git write-tree` for this tree (as in test_packaging.py)
    files = [("a-b-dir/f", "100644", b"z"), ("a.b", "100644", b"x"), ("a/b.txt", "100644", b"hello\n"),
             ("a0", "100644", b"y"), ("c.sh", "100755", b"#!/bin/sh\n")]
    assert sc._git_object("blob", b"hello\n") == "ce013625030ba8dba906f756967f9e9ca394464a"
    assert sc.git_tree_id(files) == "907679662460282522953d9fed5e55d81e668b3d"


def test_bundle_walk_follows_the_root_gitignore(tmp_path):
    root = tmp_path / "bundle"
    (root / "src" / "__pycache__").mkdir(parents=True)
    (root / "logs" / "runs").mkdir(parents=True)
    (root / ".gitignore").write_text("__pycache__/\n*.py[cod]\nlogs/*\n!logs/runs/\n!logs/runs/**\n")
    (root / "src" / "m.py").write_text("x = 1\n")
    (root / "src" / "__pycache__" / "m.cpython-312.pyc").write_bytes(b"\0")
    (root / "logs" / "other.txt").write_text("x")
    (root / "logs" / "runs" / "keep.txt").write_text("y")
    assert [rel for rel, _, _ in sc.bundle_files(root)] == [".gitignore", "logs/runs/keep.txt", "src/m.py"]


# Checks against altered inputs


def _patched_json(monkeypatch, suffix, change):
    original = sc.read_json

    def read(path):
        value = original(path)
        if str(path).endswith(suffix):
            change(value)
        return value

    monkeypatch.setattr(sc, "read_json", read)


def test_counts_catch_a_lost_mini_id(monkeypatch):
    _patched_json(monkeypatch, "tests/assets/splits.json", lambda v: v["datasets"]["mini"]["ids"].pop())
    problems = sc.check_counts(sc.Context())
    assert any(p.startswith("splits.json mini: 49 distinct ids") for p in problems)
    assert any("held out and mini do not partition" in p for p in problems)


def test_counts_catch_a_pending_derived_pin(monkeypatch):
    def pending(images):
        images["qemu-startup"].update(ref=None, index_digest=None, amd64_digest=None, template=None)

    _patched_json(monkeypatch, "tests/assets/images.json", pending)
    assert any("1 pins not filled" in p for p in sc.check_counts(sc.Context()))


def test_digest_pins_check_the_image_users_record(monkeypatch):
    """WP-v3-7: setup/image-users.json names every pinned image with its config User, and none is a user:group
    (the bundled remote backends refuse one)."""
    images = sc.read_json(sc.ASSETS / "images.json")
    record = sc.read_json(sc.TASK / "setup" / "image-users.json")
    assert sc.check_image_users(images, record) == []
    assert record["images"] == 589 and {u["user"] for u in record["users"].values()} == {""}

    def grouped(value):
        value["users"]["astropy__astropy-12907"]["user"] = "app:app"
        value["users"]["adaptive-rejection-sampler"]["amd64_digest"] = "sha256:" + "0" * 64
        del value["users"]["qemu-startup"]

    _patched_json(monkeypatch, "setup/image-users.json", grouped)
    problems = sc.check_digest_pins(sc.Context())
    assert any("1 images configure a user:group User" in p and "astropy__astropy-12907" in p for p in problems)
    assert any("1 entries name another image" in p and "adaptive-rejection-sampler" in p for p in problems)
    assert any("588 images, the pins 589" in p for p in problems)
    assert sc.check_image_users(images, {"format": 2}) == ["setup/image-users.json: not a format 1 users record"]


def test_counts_pin_the_v3_benchmark_set(monkeypatch):
    """V3_PLAN.md (WP-v3-5): the set is SWE-bench Verified and Terminal-Bench
    2.1, in tests/shards.py and round-subsets.json; the SWE-V round subset
    keeps its v2 ids and the TB2.1 round set is all 89 tasks."""
    assert sc.shards_active_benchmarks() == sc.ACTIVE_BENCHMARKS == ("swe", "tb")
    assert sc.check_counts(sc.Context()) == []

    def tb_short(subsets):
        subsets["tb"]["ids"] = subsets["tb"]["ids"][:-1]

    _patched_json(monkeypatch, "tests/assets/round-subsets.json", tb_short)
    problems = sc.check_counts(sc.Context())
    assert any("round-subsets.json tb: expected 89 sorted ids" in p for p in problems), problems
    assert any("differ from the pinned TB2.1 round set" in p for p in problems), problems
    monkeypatch.undo()
    _patched_json(monkeypatch, "tests/assets/round-subsets.json",
                  lambda v: v["tb"].__setitem__("excluded", {"qemu-startup": "x"}))
    assert any("TB2.1 population" in p for p in sc.check_counts(sc.Context()))
    monkeypatch.undo()

    def other_id(subsets):
        ids = subsets["swe"]["ids"]
        spare = next(i for i in sc.read_json(sc.ASSETS / "splits.json")["datasets"]["heldout"]["ids"] if i not in ids)
        ids[-1] = spare
        ids.sort()

    _patched_json(monkeypatch, "tests/assets/round-subsets.json", other_id)
    assert any("differ from the pinned SWE-V round subset" in p for p in sc.check_counts(sc.Context()))
    monkeypatch.undo()
    _patched_json(monkeypatch, "tests/assets/round-subsets.json", lambda v: v.__setitem__("benchmarks", ["swe"]))
    assert any(p.startswith("round-subsets.json: benchmarks") for p in sc.check_counts(sc.Context()))
    monkeypatch.undo()
    monkeypatch.setattr(sc, "shards_active_benchmarks", lambda: ("swe",))
    assert any(p.startswith("tests/shards.py: ACTIVE_BENCHMARKS") for p in sc.check_counts(sc.Context()))


def test_counts_pin_the_pilot_fast_set(monkeypatch):
    """Decisions 25, 26 and 30: the SWE-V pilot-fast set is exactly the 50
    sorted mini ids with their pinned digest, none held out and none in the
    round subset; the TB2.1 pilot-fast set is the round's 89 (V3_PLAN.md)."""
    assert sc.FAST_COUNTS == {"swe": 50, "tb": 89} and sc.FAST_SETS == {"swe": "mini", "tb": "tb21"}
    assert sc.check_counts(sc.Context()) == []
    data = sc.read_json(sc.ASSETS / "round-subsets.json")
    splits = sc.read_json(sc.ASSETS / "splits.json")["datasets"]
    ids = data[sc.FAST_KEY]["swe"]["ids"]
    assert hashlib.sha256("\n".join(sorted(ids)).encode()).hexdigest() == sc.FAST_SWE_IDS_SHA256
    assert ids == splits["mini"]["ids"] and not set(ids) & set(splits["heldout"]["ids"])
    assert data[sc.FAST_KEY]["tb"]["ids"] == data["tb"]["ids"] == sorted(splits["tb21"]["ids"])

    def held_out(subsets):  # a held out id in place of a mini id
        fast = subsets[sc.FAST_KEY]["swe"]["ids"]
        fast[-1] = next(i for i in splits["heldout"]["ids"] if i not in subsets["swe"]["ids"])
        fast.sort()

    def round_item(subsets):  # an item of the round subset in place of a mini id
        fast = subsets[sc.FAST_KEY]["swe"]["ids"]
        fast[0] = subsets["swe"]["ids"][0]
        fast.sort()

    for change, found in ((held_out, "ids touch the held out set"),
                          (held_out, "expected the 50 sorted ids of the mini split"),
                          (held_out, "differ from the pinned pilot-fast set"),
                          (round_item, "ids touch the held out set"),
                          (lambda v: v[sc.FAST_KEY]["swe"]["ids"].pop(), "expected the 50 sorted ids of the mini split"),
                          (lambda v: v[sc.FAST_KEY]["swe"]["ids"].reverse(), "expected the 50 sorted ids of the mini split"),
                          (lambda v: v[sc.FAST_KEY]["tb"]["ids"].pop(), "expected the 89 sorted ids of the tb21 split"),
                          (lambda v: v[sc.FAST_KEY]["tb"]["ids"].pop(), "ids differ from the round's TB2.1 set"),
                          (lambda v: v.pop(sc.FAST_KEY), "pilot_fast: benchmarks None"),
                          (lambda v: v[sc.FAST_KEY].__setitem__("benchmarks", ["swe"]), "pilot_fast: benchmarks")):
        _patched_json(monkeypatch, "tests/assets/round-subsets.json", change)
        assert any(found in p for p in sc.check_counts(sc.Context())), found
        monkeypatch.undo()


def test_counts_pin_three_attempts_per_pilot_item(monkeypatch):
    """Decision 30: the Judge and the evaluator both run and score 3
    attempts of every SWE-V pilot-fast item, and 5 of every TB2.1 task
    (V3_PLAN.md); another value in either file fails."""
    assert sc.FAST_REPEATS == {"swe": 3, "tb": 5} and sc.FAST_REPEATS_FILES == ("tests/judge.py", "tests/evaluator.py")
    for rel in sc.FAST_REPEATS_FILES:
        assert sc.assigned_literal(sc.TASK / rel, "FAST_REPEATS") == {"swe": 3, "tb": 5}, rel
    original = sc.assigned_literal
    for rel, value in (("tests/judge.py", {"swe": 1, "tb": 5}), ("tests/evaluator.py", None),
                       ("tests/judge.py", {"swe": 3})):
        monkeypatch.setattr(sc, "assigned_literal",
                            lambda path, name, rel=rel, value=value: value if str(path).endswith(rel)
                            and name == "FAST_REPEATS" else original(path, name))
        problems = sc.check_counts(sc.Context())
        assert any(p.startswith(f"{rel}: FAST_REPEATS") for p in problems), (rel, problems)
        monkeypatch.undo()


RUN_KIND_SOURCES = ("tests/judge.py", "tests/evaluator.py", "tests/test.sh", "setup/prepare.py", sc.STUB_AGENT)


def test_run_kinds_pin_official_and_pilot_fast(tmp_path, monkeypatch):
    """Decision 28 a: the Judge, its entry script, the evaluator and the stub
    agent know exactly official and pilot-fast; raw-released rounds belong to
    pilot-fast alone; no Judge or prepare.py code names a retired run kind."""
    assert sc.RUN_KINDS == ("official", "pilot-fast") and sc.RETIRED_RUN_KINDS == ("pilot", "pilot-raw")
    assert sc.check_run_kinds(sc.Context()) == []
    task = tmp_path / "task"
    for rel in RUN_KIND_SOURCES:
        (task / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / rel, task / rel)
    monkeypatch.setattr(sc, "TASK", task)
    monkeypatch.setattr(sc, "TESTS", task / "tests")
    assert sc.check_run_kinds(sc.Context()) == []
    cases = (
        ("tests/judge.py", 'RUN_KINDS = ("official", "pilot-fast")', 'RUN_KINDS = ("official", "pilot", "pilot-fast")',
         ["tests/judge.py: RUN_KINDS", "tests/judge.py: a retired run kind as a value"]),
        ("tests/evaluator.py", 'RUN_KINDS = ("official", "pilot-fast")', 'RUN_KINDS = ("official",)',
         ["tests/evaluator.py: RUN_KINDS"]),
        ("tests/judge.py", '"pilot-fast": ("score", "raw-released")', '"pilot-fast": ("score",)',
         ["RUN_KIND_MODES must give raw-released rounds to pilot-fast alone"]),
        ("tests/test.sh", "official | pilot-fast) ;;", "official | pilot | pilot-raw | pilot-fast) ;;",
         ["tests/test.sh: run kinds"]),
        (sc.STUB_AGENT, "run_kind=(?:official|pilot-fast) ", "run_kind=(?:official|pilot-raw|pilot-fast) ",
         [f"{sc.STUB_AGENT}: interval line run kinds"]),
        ("setup/prepare.py", "DEFAULT_SEED = ", 'RETIRED = "pilot-raw"\nDEFAULT_SEED = ',
         ["setup/prepare.py: a retired run kind as a value"]),
    )
    for rel, old, new, found in cases:
        original = (task / rel).read_text()
        assert original.count(old) == 1, (rel, old)
        (task / rel).write_text(original.replace(old, new))
        problems = sc.check_run_kinds(sc.Context())
        for text in found:
            assert any(p.startswith(text) or text in p for p in problems), (text, problems)
        (task / rel).write_text(original)
    assert sc.check_run_kinds(sc.Context()) == []
    # prose may name the retired kinds; only a value does not
    judge = (task / "tests" / "judge.py").read_text()
    assert "``pilot-raw``" in judge and sc.retired_literals(task / "tests" / "judge.py") == []


def test_digest_pins_catch_a_wrong_template(monkeypatch):
    def wrong(images):
        images["astropy__astropy-12907"]["template"] = "d153-000000000000000000aa"

    _patched_json(monkeypatch, "tests/assets/images.json", wrong)
    problems = sc.check_digest_pins(sc.Context())
    assert any("astropy__astropy-12907: template differs" in p for p in problems)


def test_nel_pins_catch_a_drifted_harbor_wheel(monkeypatch):
    _patched_json(monkeypatch, "nel-pins.json", lambda v: v["harbor"].update(wheel_sha256="0" * 64))
    assert "nel-pins.json: Harbor version or wheel sha256 differs" in sc.check_nel_pins(sc.Context())


def test_harness_catches_a_wrong_pin(monkeypatch):
    monkeypatch.setattr(sc, "HARNESS_TREE_SHA256", "0" * 64)
    problems = sc.check_harness(sc.Context())
    assert "RSI-Harness: tree sha256 differs from the pinned commit" in problems
    assert any(p.startswith(".rsi/harness-v2.json: tree_sha256") for p in problems)


def test_digest_fields_and_dockerfile_froms():
    value = {"a": {"sha256": "x", "index_digest": "sha256:" + "0" * 64}, "b": [{"lock_sha256": "1" * 64}], "c": "z"}
    assert [(w, k) for w, k, _ in sc.digest_fields(value)] == [
        ("/a/sha256", "sha256"), ("/a/index_digest", "index_digest"), ("/b/0/lock_sha256", "lock_sha256")]
    froms = sc.dockerfile_froms("FROM img@sha256:" + "0" * 64 + " AS one\nRUN x\nFROM other:tag\n")
    assert froms == {"one": "img@sha256:" + "0" * 64, "1": "other:tag"}


# Protected text


def test_protected_findings_on_planted_text():
    integrity, table = sc.protected_table()
    held = json.loads((ROOT / "tests/assets/splits.json").read_text())["datasets"]["heldout"]["ids"][0]
    with tarfile.open(ROOT / sc.SWE_TAR) as tar:
        config = json.loads(tar.extractfile(f"{held}/tests/config.json").read())
    statement = config["problem_statement"].encode()
    found = sc.protected_findings(integrity, table, "environment/x.md", "x.md", statement)
    assert any(f"protected text of swe:{held} config.problem_statement" in f for f in found), found
    own_docs = (ROOT / "instruction.md").read_bytes()  # the agent group is Work visible anyway
    assert sc.protected_findings(integrity, table, "environment/y.md", "y.md", own_docs) == []
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as tar:
        info = tarfile.TarInfo("inner/notes.txt")
        info.size = len(statement)
        tar.addfile(info, io.BytesIO(statement))
    found = sc.protected_findings(integrity, table, "environment/z.tar", "z.tar", buffer.getvalue())
    assert found and "z.tar!inner/notes.txt" in found[0]
    found = sc.protected_findings(integrity, table, "environment/w.gz", "w.gz", gzip.compress(statement))
    assert found and "w.gz!" in found[0]
    assert sc.protected_findings(integrity, table, "environment/b.bin", "b.bin", b"\0" + statement) == []


def _held_out_statement() -> str:
    held = json.loads((ROOT / "tests/assets/splits.json").read_text())["datasets"]["heldout"]["ids"][0]
    with tarfile.open(ROOT / sc.SWE_TAR) as tar:
        return json.loads(tar.extractfile(f"{held}/tests/config.json").read())["problem_statement"]


def test_protected_findings_read_escaped_and_commented_copies(monkeypatch):
    integrity, table = sc.protected_table()
    statement = _held_out_statement()  # short lines: escaping breaks every raw 64 byte window
    shapes = {
        "x.json": json.dumps({"note": statement}, indent=2),
        "x.jsonl": json.dumps({"instance_id": "a", "text": statement}) + "\n",
        "x.toml": "note = " + json.dumps(statement) + "\n",
        "x.py": "".join(f"# {line}\n" for line in statement.splitlines()) + "X = " + json.dumps("y") + "\n",
        "y.py": "X = " + json.dumps(statement) + "\n",
    }
    for name, text in shapes.items():
        found = sc.protected_findings(integrity, table, f"environment/{name}", name, text.encode())
        assert any("config.problem_statement" in f for f in found), name
    found = sc.protected_findings(integrity, table, "environment/z.gz", "x.jsonl.gz", gzip.compress(shapes["x.jsonl"].encode()))
    assert any("x.jsonl.gz!" in f for f in found)
    monkeypatch.setattr(sc, "decoded_text", lambda name, text: None)  # the raw bytes alone miss them
    for name, text in shapes.items():
        found = sc.protected_findings(integrity, table, f"environment/{name}", name, text.encode())
        assert not any("config.problem_statement" in f for f in found), name


def test_decoded_text_formats():
    assert sc.decoded_text("a.json", '{"k": ["v\\nw"]}') == "k\nv\nw"
    assert sc.decoded_text("a.tar!d/b.jsonl", '{"k": 1}\n\n{"m": "n"}\n') == "k\nm\nn"
    assert sc.decoded_text("c.jsonl.gz!", '{"k": "v"}\n') == "k\nv"
    assert sc.decoded_text("t.toml", 'k = "v"\n') == "k\nv"
    assert sc.decoded_text("m.py", 'X = "a\\tb"  # note\n') == "a\tb\n note"
    assert sc.decoded_text("tool", "#!/usr/bin/env python3\n# hi\n") == "!/usr/bin/env python3\n hi"
    assert sc.decoded_text("x.json", "{") is None and sc.decoded_text("x.md", "text") is None
    assert sc.decoded_text("s.json!/exchanges/0/body_b64", "x") is None


def test_only_mini_tar_is_left_out_of_the_protected_scan():
    assert sc.PROTECTED_SCAN_SKIP == (sc.MINI_TAR,)
    for rel in ("environment/web-replay/webreplayd.py", "environment/web-replay/acceptance.json",
                "environment/web-replay/index.json", "environment/web-replay/sphinx-doc__sphinx-8269.json",
                "environment/dev.jsonl", "environment/swebench/images.json"):
        assert not sc.under(rel, sc.PROTECTED_SCAN_SKIP), rel


def test_recorded_replay_names():
    assert sc.recorded_replay(sc.WEB_REPLAY_DIR + "sphinx-doc__sphinx-8269.json")
    assert sc.recorded_replay("environment/web-replay/x.json", "environment/web-replay/")
    for name in ("index.json", "acceptance.json", "webreplayd.py", "sub/x.json"):
        assert not sc.recorded_replay(sc.WEB_REPLAY_DIR + name), name
    assert not sc.recorded_replay(TP + "environment/x.json")


def test_protected_findings_read_decoded_web_replay_bodies():
    integrity, table = sc.protected_table()
    statement = _held_out_statement().encode()
    doc = {"exchanges": [{"method": "GET", "url": "https://www.sphinx-doc.org/x", "responses": [
        {"headers": [["Content-Encoding", "gzip"]], "body_b64": base64.b64encode(gzip.compress(statement)).decode()},
        {"headers": [], "body_b64": base64.b64encode(statement).decode()}]}]}
    data = json.dumps(doc).encode()
    found = sc.protected_findings(integrity, table, "environment/web-replay/sphinx-doc__sphinx-1.json", "s.json", data)
    assert any("!/exchanges/0/responses/0/body_b64)" in f for f in found), found
    assert any("!/exchanges/0/responses/1/body_b64)" in f for f in found), found
    # the base64 text alone carries no fingerprint; only a recorded replay is decoded
    assert sc.protected_findings(integrity, table, "environment/web-replay/index.json", "index.json", data) == []


def test_protected_check_reads_the_web_replay_code_and_records(tmp_path, monkeypatch):
    env = tmp_path / "environment"
    for rel, path in sc.tree_files(sc.ENV).items():
        target = env / rel
        if "environment/" + rel == sc.MINI_TAR:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.symlink_to(path.resolve())  # read in place
        elif path.stat().st_size <= 1024 * 1024:  # the large archives are not needed here
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, target)
    statement = _held_out_statement()
    daemon = env / "web-replay" / "webreplayd.py"
    daemon.write_text(daemon.read_text() + "".join(f"# {line}\n" for line in statement.splitlines()))
    acceptance = env / "web-replay" / "acceptance.json"
    record = json.loads(acceptance.read_text())
    record["note"] = statement
    acceptance.write_text(json.dumps(record, indent=2) + "\n")
    replay = env / "web-replay" / "sphinx-doc__sphinx-8269.json"
    doc = json.loads(replay.read_text())
    doc["exchanges"][0]["responses"][0]["body_b64"] = base64.b64encode(gzip.compress(statement.encode())).decode()
    replay.write_text(json.dumps(doc))
    monkeypatch.setattr(sc, "ENV", env)
    problems = sc.check_protected_text(sc.Context())
    for name in ("webreplayd.py", "acceptance.json", "sphinx-doc__sphinx-8269.json"):
        assert any(p.startswith(f"environment/web-replay/{name} (") and "protected text of swe:" in p
                   for p in problems), (name, problems)


# Upstream pins


def test_upstream_pins_cover_exactly_the_files_left_out_and_not_pinned_elsewhere():
    names = [n for n in sc.Context().repo_files() if sc.under(n, sc.UPSTREAM) and not sc.under(n, sc.PINNED_ELSEWHERE)]
    assert sorted(names) == sorted(sc.UPSTREAM_SHA256)
    assert all(sc.under(n, sc.UPSTREAM) and not sc.under(n, sc.PINNED_ELSEWHERE) for n in sc.UPSTREAM_SHA256)
    assert set(sc.PINNED_ELSEWHERE) <= set(sc.UPSTREAM)


def test_upstream_check_catches_an_edit_an_unpinned_file_and_a_missing_file(monkeypatch):
    pins = dict(sc.UPSTREAM_SHA256)
    edited, unpinned = sorted(pins)[0], sorted(pins)[1]
    pins[edited] = "0" * 64
    del pins[unpinned]
    pins[TP + "environment/locks/gym-gone.txt"] = "1" * 64
    monkeypatch.setattr(sc, "UPSTREAM_SHA256", pins)
    problems = sc.check_upstream(sc.Context())
    assert f"{edited}: differs from its upstream pin in UPSTREAM_SHA256" in problems
    assert any(p.startswith(f"{unpinned}: left out of the host and dash scans but not pinned") for p in problems)
    assert f"{TP}environment/locks/gym-gone.txt: pinned upstream file is missing" in problems
    assert len(problems) == 3


# This package's own files


@pytest.mark.parametrize("path", [SCRIPT, Path(__file__)], ids=lambda p: p.name)
def test_own_files_follow_the_wording_rules(path):
    text = path.read_text()
    name = path.relative_to(REPO).as_posix()
    assert not sc.name_hits(text)
    assert sc.host_problems(name, text) == []
    assert not sc.EMEN_RE.search(text)
    assert [x for _, x in sc.prose_of(name, text) if sc.dash_problems(x)] == []
