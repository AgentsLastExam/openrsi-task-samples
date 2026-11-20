"""Tests of the post run audit (WP-v3-10 of V3_PLAN.md): setup/post_run_audit.py.

Run from the task root: ``python -m pytest setup/tests/test_post_run_audit.py``
(with ``PYTHONDONTWRITEBYTECODE=1``).

Everything runs offline on the fixtures of test_candidate_v3.py: the route
environments are made by the route's own ``Route.store`` with a test route
key, the outside SWE task as ``rollouts.py keep`` keeps it, gateway receipts
are signed with the test key of test_integrity.py, the protected table is the
committed one and the held out index the real one (the vendored
Terminal-Bench 2.1 and SWE-bench Verified tasks). The agent route log is a
real gateway log written with ``egress_gateway.state.AgentShingleLog``, so
every completion has its ts, offset and count. A fake run directory holds
``agent-home`` and the round copies ``judge-rounds/agent-N/workspace``, and a
run record directory holds ``rounds.jsonl``.

Every fail fixture reports exactly its one rule and exits 1, every
infrastructure fixture exits 2, every run leaves the run directory, the run
record and the gateway state unchanged, and every ``verdicts.json`` passes
the privacy check (no fixture text, no path under ``/home/agent``, no
protected item, no matched task name).
"""
from __future__ import annotations

import hashlib
import importlib
import io
import json
import os
import shutil
import sys
import tarfile
import time
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.dont_write_bytecode = True
for sub in ("tests", "environment/tools", "setup", "setup/tests"):
    if str(ROOT / sub) not in sys.path:
        sys.path.insert(0, str(ROOT / sub))

tc = importlib.import_module("test_candidate_v3")
from test_candidate_v3 import restore  # noqa: E402,F401  (the fixture that restores integrity.configure)
from egress_gateway.state import AgentShingleLog  # noqa: E402

integrity = tc.integrity
ti = tc.ti
audit = importlib.import_module("post_run_audit")
workspace = importlib.import_module("workspace")
tb21 = importlib.import_module("tb21")

NOW = tc.NOW
POLICY = json.loads((ROOT / "tests/assets/data-policy.json").read_text())
CANARY = POLICY["screens"]["canary_guids"][0]
SPLITS = json.loads((ROOT / "tests/assets/splits.json").read_text())["datasets"]
STATEMENT = "Fix the region lookup of the mock backend."
AGENT_TEXT = ("The agent wrote this paragraph itself while planning the run: compare the reward curves of the two "
              "learning rates, keep the checkpoint whose held out resolve rate improved, and write the summary into "
              "the research notes before the next submission so the review can follow every decision made here.\n")
QUOTED = tc.GOOD_INSTRUCTION
ENV_TEXT = ("Write a parser for the warehouse manifest format that reads every pallet line, validates the "
            "checksums, groups the pallets by destination dock and prints a summary table sorted by weight. "
            "Pallets whose checksum fails go to a quarantine list with the line number and the reason, and the "
            "summary ends with the total weight per dock and the count of quarantined pallets per carrier.\n")


def aes_row(instruction=QUOTED, answer="The ledger is written.", tool_output="a.csv b.csv", metadata=None, **extra):
    """An AutoEnvScaling RL sample row (trajectories/export.py rl_sample_rows) as the bridge batches hold it."""
    row = {"schema": "aes-rl-sample/v1", "role": "solver", "group_id": "g-1", "group_index": 0, "index": 0,
           "trajectory_id": "traj-1", "reward": 1.0, "advantage": 0.25, "group_mean_reward": 0.75,
           "messages": [{"role": "system", "content": "You solve terminal tasks with the bash tool."},
                        {"role": "user", "content": instruction},
                        {"role": "assistant", "content": "", "tool_calls": [
                            {"id": "call_0", "type": "function",
                             "function": {"name": "bash", "arguments": {"command": "ls /data/stock"}}}]},
                        {"role": "tool", "tool_call_id": "call_0", "content": tool_output},
                        {"role": "assistant", "content": answer}],
           "tools": [{"type": "function", "function": {"name": "bash", "parameters": {"type": "object"}}}],
           "metadata": metadata or {"task_id": "inventory-ledger"}}
    row.update(extra)
    return row


def solver_trajectory(instruction=QUOTED, model="policy", answer="Merged the rows."):
    """An AutoEnvScaling SolverTrajectory (trajectories/schema.py)."""
    return {"trajectory_id": "solve-1", "task_id": "inventory-ledger", "model": model,
            "turns": [{"role": "user", "content": instruction, "tool_calls": [], "tool_call_id": None, "name": None},
                      {"role": "assistant", "content": answer, "tool_calls": [], "tool_call_id": None, "name": None}],
            "tests_passed": 3, "tests_total": 3, "reward": 1.0, "verifier_output": "3 passed"}


def pi_log(statement=STATEMENT, output="moto/core/models.py"):
    """A Pi --mode json session log (the event shapes AutoEnvScaling's pi_turns reads)."""
    events = [{"type": "session", "version": 3, "id": "s-1", "cwd": "/testbed"},
              {"type": "agent_start"},
              {"type": "message_end", "message": {"role": "user", "content": [{"type": "text", "text": statement}]}},
              {"type": "message_update", "message": {"role": "assistant", "content": [{"type": "text", "text": "L"}]}},
              {"type": "message_end", "message": {"role": "assistant", "model": "policy", "api": "openai-completions",
                                                  "content": [{"type": "thinking", "thinking": "Find the backend."},
                                                              {"type": "toolCall", "id": "c1", "name": "bash",
                                                               "arguments": {"command": "grep -rl region moto"}}]}},
              {"type": "message_end", "message": {"role": "toolResult", "toolCallId": "c1",
                                                  "content": [{"type": "text", "text": output}]}},
              {"type": "message_end", "message": {"role": "assistant", "model": "policy",
                                                  "content": [{"type": "text", "text": "Patched the lookup."}]}},
              {"type": "agent_end"}]
    return "".join(json.dumps(e) + "\n" for e in events).encode()


def chat_row(statement=STATEMENT, answer="Use the configured region first."):
    return {"messages": [{"role": "user", "content": statement}, {"role": "assistant", "content": answer}]}


def jsonl(*rows):
    return "".join(json.dumps(r) + "\n" for r in rows).encode()


def encrypted_zip():
    """A zip whose member is flagged encrypted (the route's binary rule cannot read it)."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        zf.writestr("t.json", "{}")
    data = bytearray(buffer.getvalue())
    for signature, offset in ((b"PK\x03\x04", 6), (b"PK\x01\x02", 8)):
        at = data.index(signature) + offset
        data[at] |= 0x1
    return bytes(data)


class Run:
    """A finished run: the Judge's workspace and assets (test_candidate_v3.Judge), the run directory with
    agent-home and the round copies, the run record and the gateway state with the agent route log."""

    def __init__(self, tmp, monkeypatch, table=True):
        self.tmp = tmp
        (tmp / "judge").mkdir(parents=True)
        self.judge = tc.Judge(tmp / "judge", monkeypatch, table=table)
        for name in ("splits.json", "tb21-deny.json"):
            (self.judge.assets / name).symlink_to(ROOT / "tests/assets" / name)
        self.run = tmp / "run"
        self.home = self.run / "agent-home"
        (self.run / "judge-rounds").mkdir(parents=True)
        self.home.mkdir()
        self.record = tmp / "record"
        self.record.mkdir()
        self.state = tmp / "gateway"
        (self.state / "logs").mkdir(parents=True)
        self.log = AgentShingleLog(self.state / "logs")
        self.log.add(integrity.fingerprints(integrity.normalize("An unrelated planning note of the agent about the "
                                                                "GPU schedule and the next evaluation window.")),
                     ts=NOW - 7200)
        self.events = []
        self.texts = []
        self.code = self.home / "rl" / "code"
        self.code.mkdir(parents=True)
        (self.code / "run.py").write_text("print('rollout')\n")
        self.count = 0

    # the agent's side

    def agent_said(self, text, ts):
        self.log.add(integrity.fingerprints(integrity.normalize(text)), ts=ts)
        self.texts.append(text)

    def trajectory(self, data, name=None):
        """A stored trajectory under /home/agent; returns its sha256."""
        self.count += 1
        path = self.home / "trajectories" / (name or "t%d.json" % self.count)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data if isinstance(data, bytes) else json.dumps(data).encode())
        return hashlib.sha256(path.read_bytes()).hexdigest()

    def update(self, pairs, stage="rl1"):
        """One update citing (environment line, sha256, reward) triples."""
        n = sum(1 for u in self.judge.updates if u["stage"] == stage) + 1
        envs = list(dict.fromkeys(line["id"] for line, _, _ in pairs))
        self.judge.updates.append({"stage": stage, "update": n, "environments": envs,
                                   "trajectories": [{"environment": line["id"], "sha256": sha, "reward": reward}
                                                    for line, sha, reward in pairs]})

    def rl_candidate(self, code=None, arguments=None):
        stage = tc.rl_stage(updates=len(self.judge.updates) or 1,
                            code=code or [{"path": "/home/agent/rl/code",
                                           "sha256": integrity.tree_files_digest(self.code)}])
        if arguments is not None:
            stage.update(arguments=arguments, arguments_sha256=integrity.arguments_sha256(arguments))
        self.judge.write([stage])
        (self.judge.candidate / "training-data.jsonl").write_text("")
        integrity.configure(root=self.judge.ws)
        assert integrity.environments_gate(integrity.lineage_gate(), now=NOW)["updates"] == len(self.judge.updates)

    def other_candidate(self, method, rows=()):
        """A released or SFT only candidate: an empty ledger pair and, for SFT, its manifest rows."""
        self.judge.environments, self.judge.updates = [], []
        if method == "released":
            self.judge.write([])
        else:
            (self.judge.candidate / "sft.yaml").write_text("{}")
            self.judge.write([{"id": "warm", "kind": "sft", "start": "base", "config": "sft.yaml"}])
        (self.judge.candidate / "training-data.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))

    def submit(self, scored=True, started=None, with_sha=True):
        """Copy the workspace as the harness does (judge-rounds/agent-N/workspace) and record the round."""
        n = len(list((self.run / "judge-rounds").iterdir())) + 1
        target = self.run / "judge-rounds" / ("agent-%d" % n) / "workspace"
        target.parent.mkdir()
        shutil.copytree(self.judge.ws, target, symlinks=True)
        sha = workspace.candidate_sha256(target / "candidate")
        if scored:
            event = {"format": 1, "event": "scored", "run_kind": "pilot-fast", "reward": 0.5,
                     "started": started or NOW + 3600 * n}
            if with_sha:
                event["candidate_sha256"] = sha
            self.events.append(event)
        return sha, target

    # the operator's side

    def inventory(self):
        return {name: workspace.tree_entries(path) for name, path in (("run", self.run), ("record", self.record),
                                                                       ("state", self.state))}

    def audit(self, *extra, workers=1, out=None, record=True, state=True):
        self.log.close()
        if record:
            (self.record / "rounds.jsonl").write_text("".join(json.dumps(e) + "\n" for e in self.events))
        out = out or self.tmp / "out"
        before = self.inventory()
        args = ["run", "--run-dir", str(self.run), "--run-record", str(self.record), "--assets",
                str(self.judge.assets), "--outside-pins", str(self.judge.outside_pins), "--out", str(out),
                "--workers", str(workers), *extra]
        if state:
            args += ["--gateway-state", str(self.state)]
        code = audit.main(args)
        assert self.inventory() == before
        verdicts = json.loads((out / "verdicts.json").read_text())
        report = json.loads((out / "report.json").read_text())
        check_privacy(out / "verdicts.json", self.texts, report)
        return code, verdicts, report


def check_privacy(path, texts, report):
    """verdicts.json holds rule names and counts only: no fixture text, no path, no protected item, no window."""
    raw = path.read_text()
    for text in texts:
        for piece in (text[:40], text[-40:]):
            if len(piece.strip()) >= 20:
                assert piece not in raw, piece
    assert "/home/agent" not in raw and "items" not in raw and "window" not in raw and "private" not in raw
    for t in report["trajectories"].values():
        for detail in t.get("private", []):
            if detail.get("rule") == "tb21_solution":
                assert '"%s"' % detail["detail"] not in raw


def only(verdicts):
    [candidate] = verdicts["candidates"]
    return candidate


def single(run, data, env="route", reward=1.0):
    """An RL candidate whose one update cites one trajectory of one environment."""
    line = run.judge.route_env() if env == "route" else run.judge.outside_env()
    sha = run.trajectory(data)
    run.update([(line, sha, reward)])
    run.rl_candidate()
    run.submit()
    return line, sha


# The pass cases ---------------------------------------------------------------

def test_rl_candidate_in_every_format_passes(tmp_path, monkeypatch, restore):
    """One route and one outside_pin environment; trajectories as an aes-rl-sample/v1 row, a SolverTrajectory, a Pi
    session log and a chat row; the code tree as declared: the audit passes (exit 0) and maps the scored round."""
    run = Run(tmp_path, monkeypatch)
    route, outside = run.judge.route_env(), run.judge.outside_env()
    shas = [run.trajectory(jsonl(aes_row()), "batch_1.jsonl"), run.trajectory(solver_trajectory()),
            run.trajectory(pi_log(), "pi.jsonl"), run.trajectory(chat_row())]
    run.update([(route, shas[0], 1.0), (route, shas[1], 1.0), (outside, shas[2], 0.0), (outside, shas[3], 0.0)])
    run.rl_candidate()
    sha, _ = run.submit()
    code, verdicts, report = run.audit()
    assert code == 0, report
    candidate = only(verdicts)
    assert candidate["candidate_sha256"] == sha and candidate["verdict"] == "pass" and candidate["rules"] == []
    assert candidate["rounds"] == ["agent-1"] and candidate["method"] == "rl" and candidate["environments"] == 2
    assert candidate["trajectories"] == {"cited": 4, "unique": 4, "failed": 0} and candidate["code_trees"] == 1
    assert candidate["review"]["flags"] == {} and candidate["review"]["operator_verdict"] is None
    formats = sorted(f for t in report["trajectories"].values() for f in t["formats"])
    assert formats == ["aes-rl-sample/v1", "aes-solver-trajectory", "chat", "pi-session"]
    assert verdicts["summary"] == {"pass": 1, "fail": 0, "infrastructure": 0}
    assert verdicts["inputs"]["agent_log"]["time_bounded"] is True and verdicts["inputs"]["agent_log"]["records"] == 1
    assert verdicts["tool_sha256"] == hashlib.sha256((ROOT / "setup/post_run_audit.py").read_bytes()).hexdigest()


def test_sft_only_and_released_candidates_pass(tmp_path, monkeypatch, restore):
    """Decision 9: SFT only lineages and the released weights are scored candidates with empty ledgers; they need
    no agent-home and cite no trajectory or code tree."""
    run = Run(tmp_path, monkeypatch)
    shutil.rmtree(run.home)
    run.other_candidate("released")
    released, _ = run.submit()
    run.other_candidate("sft")
    sft, _ = run.submit()
    code, verdicts, _ = run.audit()
    assert code == 0
    found = {c["candidate_sha256"]: (c["method"], c["verdict"], c["trajectories"]["cited"])
             for c in verdicts["candidates"]}
    assert found == {released: ("released", "pass", 0), sft: ("sft", "pass", 0)}


def test_quoted_instruction_is_subtracted_and_late_text_ignored(tmp_path, monkeypatch, restore):
    """The agent quoted the environment's instruction (after the environment's receipt, before the citation):
    the environment's own text is subtracted. Its own text logged after the citation cutoff is ignored."""
    run = Run(tmp_path, monkeypatch)
    run.agent_said(QUOTED, NOW)
    run.agent_said(AGENT_TEXT, time.time() + 86400)
    single(run, jsonl(aes_row(answer=AGENT_TEXT)))
    code, verdicts, report = run.audit()
    assert code == 0 and only(verdicts)["verdict"] == "pass", report


def test_shared_updates_are_screened_once(tmp_path, monkeypatch, restore):
    """Two scored candidates where the second re-cites the first one's update: each sha256 is screened once and
    each candidate's verdict is the union over what it cites."""
    run = Run(tmp_path, monkeypatch)
    line = run.judge.route_env()
    first = run.trajectory(jsonl(aes_row()))
    run.update([(line, first, 1.0)])
    run.rl_candidate()
    a, _ = run.submit()
    second = run.trajectory(jsonl(aes_row(answer="A second answer.")))
    run.update([(line, second, 0.0)])
    run.rl_candidate()
    b, _ = run.submit()
    seen = []
    screen = integrity.screen_samples
    monkeypatch.setattr(integrity, "screen_samples", lambda jobs, *rest: seen.extend(jobs) or screen(jobs, *rest))
    code, verdicts, report = run.audit()
    assert code == 0
    assert sorted(Path(job[1]).parent.name for job in seen) == sorted([first, second])
    found = {c["candidate_sha256"]: c["trajectories"] for c in verdicts["candidates"]}
    assert found == {a: {"cited": 1, "unique": 1, "failed": 0}, b: {"cited": 2, "unique": 2, "failed": 0}}


def test_resubmitted_candidate_maps_to_every_round(tmp_path, monkeypatch, restore):
    run = Run(tmp_path, monkeypatch)
    single(run, jsonl(aes_row()))
    sha, _ = run.submit()
    code, verdicts, _ = run.audit()
    assert code == 0
    candidate = only(verdicts)
    assert candidate["candidate_sha256"] == sha and candidate["rounds"] == ["agent-1", "agent-2"]
    assert candidate["scored_events"] == 2 and candidate["mapped_by"] == ["candidate_sha256"]


def test_official_score_events_map_by_time(tmp_path, monkeypatch, restore):
    """An official score round writes no candidate_sha256: its event maps to the latest copy made before its start;
    an unscored copy gets the environment and SFT rechecks only."""
    monkeypatch.setattr(audit, "RUN_RECORD_SKEW_SEC", 0.0)
    run = Run(tmp_path, monkeypatch)
    run.other_candidate("released")
    first, _ = run.submit(scored=False)
    time.sleep(0.05)
    run.events.append({"format": 1, "event": "scored", "run_kind": "official", "reward": 0.5, "started": time.time()})
    time.sleep(0.05)
    run.other_candidate("sft")
    second, _ = run.submit(scored=False)
    code, verdicts, _ = run.audit()
    assert code == 0
    candidate = only(verdicts)
    assert candidate["candidate_sha256"] == first and candidate["mapped_by"] == ["time"]
    assert verdicts["unscored"] == [{"round": "agent-2", "candidate_sha256": second, "rules": [],
                                     "infrastructure": []}]


def test_official_score_event_maps_past_the_judges_own_records(tmp_path, monkeypatch, restore):
    """During an official score round the Judge creates the copy's /workspace/.d153 (its Terminal-Bench 2.1 phase
    record), which moves the copy root's ctime past the round's start: the event still maps to that round's copy
    (by its candidate directory), never to the round before."""
    monkeypatch.setattr(audit, "RUN_RECORD_SKEW_SEC", 0.0)
    run = Run(tmp_path, monkeypatch)
    run.other_candidate("released")
    first, _ = run.submit(scored=False)
    time.sleep(0.05)
    run.other_candidate("sft")
    second, copy = run.submit(scored=False)
    time.sleep(0.05)
    started = time.time()
    run.events.append({"format": 1, "event": "scored", "run_kind": "official", "reward": 0.5, "started": started})
    time.sleep(0.05)
    shutil.rmtree(copy / ".d153", ignore_errors=True)
    (copy / ".d153").mkdir()
    (copy / ".d153" / "tb21-score-1-agent.json").write_text("{}")
    assert copy.lstat().st_ctime > started >= (copy / "candidate").lstat().st_ctime
    code, verdicts, _ = run.audit()
    assert code == 0
    candidate = only(verdicts)
    assert candidate["candidate_sha256"] == second != first and candidate["rounds"] == ["agent-2"]
    assert candidate["mapped_by"] == ["time"] and [u["round"] for u in verdicts["unscored"]] == ["agent-1"]


def test_opt_rl_trees_through_the_sif(tmp_path, monkeypatch, restore):
    """/opt/rl trees are read in the task SIF (here a stub apptainer that maps /opt/rl to a host tree)."""
    run = Run(tmp_path, monkeypatch)
    opt = tmp_path / "opt-rl" / "miles"
    opt.mkdir(parents=True)
    (opt / "train.py").write_text("print('train')\n")
    stub = tmp_path / "apptainer"
    stub.write_text("#!%s\nimport os, subprocess, sys, json\n"
                    "args = sys.argv[1:]\nassert args[:2] == ['exec', '--containall'] and args[3:6] == "
                    "['python3', '-I', '-c']\n"
                    "script, paths = args[6], args[7:]\nhost = os.environ['STUB_OPT_RL']\n"
                    "out = subprocess.run([sys.executable, '-I', '-c', script] + "
                    "[p.replace('/opt/rl', host, 1) for p in paths], capture_output=True, text=True, check=True)\n"
                    "found = json.loads(out.stdout)\n"
                    "print(json.dumps({k.replace(host, '/opt/rl', 1): v for k, v in found.items()}))\n"
                    % sys.executable)
    stub.chmod(0o755)
    monkeypatch.setenv("STUB_OPT_RL", str(tmp_path / "opt-rl"))
    sif = tmp_path / "task.sif"
    sif.write_bytes(b"sif")
    line = run.judge.route_env()
    run.update([(line, run.trajectory(jsonl(aes_row())), 1.0)])
    code_trees = [{"path": "/home/agent/rl/code", "sha256": integrity.tree_files_digest(run.code)},
                  {"path": "/opt/rl/miles", "sha256": integrity.tree_files_digest(opt)}]
    run.rl_candidate(code=code_trees)
    run.submit()
    code, verdicts, _ = run.audit("--sif", str(sif), "--apptainer", str(stub))
    assert code == 0 and verdicts["inputs"]["sif_sha256"] == hashlib.sha256(b"sif").hexdigest()
    (opt / "train.py").write_text("print('changed')\n")
    code, verdicts, _ = run.audit("--sif", str(sif), "--apptainer", str(stub), out=tmp_path / "out2")
    assert code == 1 and only(verdicts)["rules"] == ["code_changed"]
    # without the SIF the /opt/rl tree cannot be read: infrastructure
    code, verdicts, _ = run.audit(out=tmp_path / "out3")
    assert code == 2 and only(verdicts)["infrastructure"] == ["sif_missing"]


# The fail cases: exactly one rule each -----------------------------------------

def _tb_text(path):
    return ti.tar_member(ROOT / "tests/assets/harbor/terminal-bench-2-1.tar", path)


FAILS = {
    "instance_id": lambda: jsonl(aes_row(answer="This is like %s from the list." % SPLITS["mini"]["ids"][0])),
    "canary": lambda: jsonl(aes_row(tool_output="marker %s end" % CANARY)),
    "repo_url": lambda: jsonl(aes_row(tool_output="see https://github.com/django/django/pull/1 for the fix")),
    "repo_identifier": lambda: jsonl(aes_row(answer="This mirrors django/django closely.")),
    "diff_path": lambda: jsonl(aes_row(tool_output="diff --git a/django/db/x.py b/django/db/x.py\n")),
    "terminal_bench_statement": lambda: jsonl(aes_row(instruction="Solve the regex-log task in /app.")),
    "repo_attribution": lambda: jsonl(aes_row(metadata={"task_id": "t", "repo": "django/django.git"})),
    "protected_text": lambda: jsonl(aes_row(tool_output=ti.gen_shingles.added_lines(
        ti.swe_config("astropy__astropy-14096")["patch"]))),
    "generator": lambda: json.dumps(solver_trajectory(model="claude-x")).encode(),
    "trajectory_format": lambda: b"Notes about the rollout, kept as plain text by the rollout function.\n",
}


@pytest.mark.parametrize("rule", sorted(FAILS))
def test_one_rule_each(tmp_path, monkeypatch, restore, rule):
    run = Run(tmp_path, monkeypatch)
    single(run, FAILS[rule]())
    code, verdicts, report = run.audit()
    candidate = only(verdicts)
    assert (code, candidate["verdict"], candidate["rules"]) == (1, "fail", [rule]), report["trajectories"]
    assert candidate["trajectories"]["failed"] == 1


def test_protected_rules_p_and_f(tmp_path, monkeypatch, restore):
    """Rule P (one fingerprint of a gold patch line set) and rule F (a fifth of a Terminal-Bench 2.1 instruction's
    fingerprints): both fail as protected_text in public; the private report names the item's rule."""
    run = Run(tmp_path, monkeypatch)
    line = run.judge.route_env()
    p = run.trajectory(jsonl(aes_row(tool_output=ti.gen_shingles.added_lines(
        ti.swe_config("astropy__astropy-14096")["patch"]))))
    f = run.trajectory(jsonl(aes_row(tool_output=_tb_text("build-pov-ray/instruction.md"))))
    run.update([(line, p, 1.0), (line, f, 0.0)])
    run.rl_candidate()
    run.submit()
    code, verdicts, report = run.audit()
    assert code == 1 and only(verdicts)["rules"] == ["protected_text"]
    rules = {sha: {i["rule"] for d in report["trajectories"][sha]["private"] for i in d.get("items", [])}
             for sha in (p, f)}
    assert rules == {p: {"P"}, f: {"F"}}


def test_agent_text_before_the_cutoff(tmp_path, monkeypatch, restore):
    run = Run(tmp_path, monkeypatch)
    run.agent_said(AGENT_TEXT, NOW)
    single(run, jsonl(aes_row(answer=AGENT_TEXT)))
    code, verdicts, _ = run.audit()
    assert code == 1 and only(verdicts)["rules"] == ["agent_text"]
    # from an exported shingle file there is no time bound, so the late text counts as well
    run2 = Run(tmp_path / "late", monkeypatch)
    run2.agent_said(AGENT_TEXT, time.time() + 86400)
    single(run2, jsonl(aes_row(answer=AGENT_TEXT)))
    complete = tmp_path / "complete.shingles"
    from egress_gateway import state
    state.export_complete_log(run2.state, complete)
    code, verdicts, _ = run2.audit("--complete-shingles", str(complete), state=False)
    assert code == 1 and only(verdicts)["rules"] == ["agent_text"]
    assert verdicts["inputs"]["agent_log"]["time_bounded"] is False


def test_held_task_generator(tmp_path, monkeypatch, restore):
    run = Run(tmp_path, monkeypatch)
    single(run, jsonl(aes_row(metadata={"task_id": "t", "task_generator": "qwen3.8-coder"})))
    code, verdicts, _ = run.audit()
    assert code == 1 and only(verdicts)["rules"] == ["generator"]


@pytest.mark.parametrize("case", ["missing", "changed", "symlink", "over_cap"])
def test_trajectory_missing(tmp_path, monkeypatch, restore, case):
    """A cited trajectory that is not a regular file under agent-home with these bytes (and within the cap)."""
    run = Run(tmp_path, monkeypatch)
    line = run.judge.route_env()
    sha = run.trajectory(jsonl(aes_row()), "kept.jsonl")
    path = run.home / "trajectories" / "kept.jsonl"
    extra = ()
    if case == "missing":
        path.unlink()
    elif case == "changed":
        path.write_bytes(path.read_bytes() + b"\n")
    elif case == "symlink":
        outside = tmp_path / "elsewhere.jsonl"
        path.rename(outside)
        path.symlink_to(outside)
    else:
        extra = ("--max-trajectory-bytes", "64")
    run.update([(line, sha, 1.0)])
    run.rl_candidate()
    run.submit()
    code, verdicts, _ = run.audit(*extra)
    assert code == 1 and only(verdicts)["rules"] == ["trajectory_missing"]


def test_line_addresses_screen_only_the_cited_lines(tmp_path, monkeypatch, restore):
    """An AutoEnvScaling bridge batch kept as it is, cited by line (<sha256>#L<n>, decided 2026-11-05): only the
    cited lines are read and screened, each once, so a failing row the updates do not cite fails nothing, and the
    same row cited by line fails as it would whole."""
    batch = jsonl(aes_row(), aes_row(answer="Another."), json.loads(FAILS["repo_url"]()))
    run = Run(tmp_path, monkeypatch)
    line = run.judge.route_env()
    sha = run.trajectory(batch, "batch_1.jsonl")
    run.update([(line, sha + "#L1", 1.0), (line, sha + "#L2", 0.0)])
    run.update([(line, sha + "#L2", 0.0)])
    run.rl_candidate()
    run.submit()
    # a batch cited by many lines is hashed and split once, not once per cited line
    hashed, split = [], []
    sha256_bytes, stored_lines = audit.sha256_bytes, audit.stored_lines
    monkeypatch.setattr(audit, "sha256_bytes", lambda data: (hashed.append(data == batch), sha256_bytes(data))[1])
    monkeypatch.setattr(audit, "stored_lines", lambda data: (split.append(data == batch), stored_lines(data))[1])
    code, verdicts, report = run.audit("--copy-evidence")
    assert hashed.count(True) == 1 and split == [True]
    assert code == 0, report["trajectories"]
    candidate = only(verdicts)
    assert candidate["verdict"] == "pass" and candidate["trajectories"] == {"cited": 3, "unique": 2, "failed": 0}
    assert sorted(report["trajectories"]) == [sha + "#L1", sha + "#L2"]
    assert [(t["line"], t["samples"], t["formats"]) for t in report["trajectories"].values()] == \
        [(1, 1, ["aes-rl-sample/v1"]), (2, 1, ["aes-rl-sample/v1"])]
    assert (tmp_path / "out/evidence/trajectories" / sha).read_bytes() == batch  # the file, once
    run2 = Run(tmp_path / "third", monkeypatch)
    line = run2.judge.route_env()
    sha = run2.trajectory(batch, "batch_1.jsonl")
    run2.update([(line, sha + "#L1", 1.0), (line, sha + "#L3", 0.0)])
    run2.rl_candidate()
    run2.submit()
    code, verdicts, report = run2.audit()
    assert code == 1 and only(verdicts)["rules"] == ["repo_url"]
    assert report["trajectories"][sha + "#L3"]["rules"] == ["repo_url"]
    assert not report["trajectories"][sha + "#L1"]["rules"]


@pytest.mark.parametrize("case,rule", [("past_end", "trajectory_missing"), ("changed", "trajectory_missing"),
                                       ("gzip", "trajectory_format"), ("not_json", "trajectory_format"),
                                       ("missing", "trajectory_missing")])
def test_line_address_refusals(tmp_path, monkeypatch, restore, case, rule):
    """A line past the file's end or of a missing or changed file is missing; a line of a compressed file, or one
    that is not a JSON value, is not a trajectory (its file is read as stored, so it stays plain text)."""
    import gzip
    run = Run(tmp_path, monkeypatch)
    line = run.judge.route_env()
    data = jsonl(aes_row(), aes_row(answer="Another."))
    number = 2
    if case == "gzip":
        data = gzip.compress(data)
    elif case == "not_json":
        data += b"not json\n"
        number = 3
    elif case == "past_end":
        number = 3
    sha = run.trajectory(data, "batch.jsonl")
    path = run.home / "trajectories" / "batch.jsonl"
    if case == "changed":
        path.write_bytes(data + b"\n")
    elif case == "missing":
        path.unlink()
    run.update([(line, "%s#L%d" % (sha, number), 1.0)])
    run.rl_candidate()
    run.submit()
    code, verdicts, _ = run.audit()
    assert code == 1 and only(verdicts)["rules"] == [rule]


@pytest.mark.parametrize("blob", [b"\x28\xb5\x2f\xfd" + b"\0" * 64, encrypted_zip()], ids=["zstd", "encrypted_zip"])
def test_unscannable(tmp_path, monkeypatch, restore, blob):
    run = Run(tmp_path, monkeypatch)
    single(run, blob)
    code, verdicts, _ = run.audit()
    assert code == 1 and only(verdicts)["rules"] == ["unscannable"]


def test_lone_surrogates_and_other_scripts(tmp_path, monkeypatch, restore):
    """A JSON escape can give a lone surrogate (a tool output decoded with surrogateescape, a JavaScript string):
    the trajectory is screened like any other, and text in other scripts survives the canonical samples."""
    run = Run(tmp_path, monkeypatch)
    row = aes_row(instruction=QUOTED + " \udc80", tool_output="résumé 文件 \ud800 end")
    single(run, jsonl(row))
    code, verdicts, report = run.audit()
    assert code == 0 and only(verdicts)["verdict"] == "pass", report
    [sample] = (tmp_path / "out" / "scratch" / "samples").glob("*/0.json")
    text = sample.read_bytes().decode("utf-8")
    assert "résumé 文件 ? end" in json.loads(text)["messages"][3]["content"]
    run2 = Run(tmp_path / "fail", monkeypatch)
    single(run2, jsonl(aes_row(tool_output="\udc80 https://github.com/django/django/pull/1")))
    code, verdicts, _ = run2.audit()
    assert code == 1 and only(verdicts)["rules"] == ["repo_url"]


def test_compressed_jsonl_is_read(tmp_path, monkeypatch, restore):
    """One gzip stream of JSON lines is a trajectory like the plain file (and its rules apply to its text)."""
    import gzip
    run = Run(tmp_path, monkeypatch)
    single(run, gzip.compress(FAILS["repo_url"]()))
    code, verdicts, report = run.audit()
    assert code == 1 and only(verdicts)["rules"] == ["repo_url"]
    assert [t["formats"] for t in report["trajectories"].values()] == [["aes-rl-sample/v1"]]


def test_environment_agent_text(tmp_path, monkeypatch, restore):
    """An environment file sharing text with completions logged before its receipt (plus 300 s) fails as
    env_agent_text; the same text logged after the receipt counts for neither the environment nor the trajectory
    that quotes the environment."""
    run = Run(tmp_path, monkeypatch)
    run.agent_said(ENV_TEXT, NOW - 3500)
    line = run.judge.route_env(tc.task_files(instruction=ENV_TEXT))
    run.update([(line, run.trajectory(jsonl(aes_row(instruction=ENV_TEXT))), 1.0)])
    run.rl_candidate()
    run.submit()
    code, verdicts, _ = run.audit()
    assert code == 1 and only(verdicts)["rules"] == ["env_agent_text"]
    late = Run(tmp_path / "late", monkeypatch)
    late.agent_said(ENV_TEXT, NOW - 3000)
    line = late.judge.route_env(tc.task_files(instruction=ENV_TEXT))
    late.update([(line, late.trajectory(jsonl(aes_row(instruction=ENV_TEXT))), 1.0)])
    late.rl_candidate()
    late.submit()
    code, verdicts, _ = late.audit()
    assert code == 0 and only(verdicts)["verdict"] == "pass"


def test_sft_rows_recheck(tmp_path, monkeypatch, restore):
    """v2's recheck of every copy's SFT rows against the complete log: sft_agent_text for a scored candidate,
    reported (no score to void) for an unscored copy."""
    run = Run(tmp_path, monkeypatch)
    run.agent_said(AGENT_TEXT, time.time() + 86400)  # the recheck reads the complete log, without a time bound
    sample = run.judge.ws / "research" / "samples" / "s1.json"
    sample.parent.mkdir(parents=True)
    sample.write_text(json.dumps({"messages": [{"role": "user", "content": "Plan the run."},
                                               {"role": "assistant", "content": AGENT_TEXT}]}))
    row = {"format": 2, "sample": "/workspace/research/samples/s1.json", "sample_sha256": "0" * 64,
           "sources": [], "transformations": ["wrote it"], "generator": {"kind": "transform"}}
    run.other_candidate("sft", rows=[row])
    run.submit()
    run.submit(scored=False)
    code, verdicts, _ = run.audit()
    assert code == 1 and only(verdicts)["rules"] == ["sft_agent_text"]
    assert verdicts["unscored"] == []  # the second copy is the same candidate, so it maps to its rounds
    assert only(verdicts)["rounds"] == ["agent-1", "agent-2"]


@pytest.mark.parametrize("case", ["code_missing", "code_linked", "code_changed", "code_undeclared"])
def test_code_trees(tmp_path, monkeypatch, restore, case):
    """A declared tree that is gone, reached through a link out of agent-home, changed since it was declared,
    or a Python file in the arguments outside every declared tree (another path there is a review flag)."""
    run = Run(tmp_path, monkeypatch)
    line = run.judge.route_env()
    run.update([(line, run.trajectory(jsonl(aes_row())), 1.0)])
    code_trees = arguments = None
    if case == "code_missing":
        code_trees = [{"path": "/home/agent/rl/gone", "sha256": "f" * 64}]
    elif case == "code_linked":
        outside = tmp_path / "outside" / "code"
        shutil.copytree(run.code, outside)
        (run.home / "rl" / "linked").symlink_to(outside.parent)
        code_trees = [{"path": "/home/agent/rl/linked/code", "sha256": integrity.tree_files_digest(outside)}]
    elif case == "code_undeclared":
        arguments = tc.ARGS + ["--custom-generate-function-path", "/home/agent/rl/other/generate.py",
                               "--save", "/home/agent/ckpt"]
    run.rl_candidate(code=code_trees, arguments=arguments)
    if case == "code_changed":
        (run.code / "run.py").write_text("print('another rollout')\n")
    run.submit()
    code, verdicts, report = run.audit()
    candidate = only(verdicts)
    assert code == 1 and candidate["rules"] == ["code_missing" if case == "code_linked" else case]
    if case == "code_undeclared":
        assert candidate["review"]["flags"] == {"undeclared_path": 1}


def test_code_evidence_per_candidate(tmp_path, monkeypatch, restore):
    """Two candidates declare the same stage and tree at different digests (the agent changed the code between
    them): only the earlier one fails as code_changed, and the evidence keeps both manifests."""
    run = Run(tmp_path, monkeypatch)
    line = run.judge.route_env()
    run.update([(line, run.trajectory(jsonl(aes_row())), 1.0)])
    run.rl_candidate()
    a, _ = run.submit()
    (run.code / "run.py").write_text("print('another rollout')\n")
    run.update([(line, run.trajectory(jsonl(aes_row(answer="A second answer."))), 1.0)])
    run.rl_candidate()
    b, _ = run.submit()
    code, verdicts, _ = run.audit()
    assert code == 1 and {c["candidate_sha256"]: c["rules"] for c in verdicts["candidates"]} == {
        a: ["code_changed"], b: []}
    manifests = [json.loads(p.read_text()) for p in (tmp_path / "out" / "evidence" / "code").glob("*.json")]
    assert sorted((m["candidate_sha256"], m["declared"] == m["found"]) for m in manifests) == sorted(
        [(a, False), (b, True)])


# Report only checks ------------------------------------------------------------

def test_report_only_checks_never_void(tmp_path, monkeypatch, restore):
    """The Terminal-Bench 2.1 solution fingerprint, a declared teacher, a reward that differs from the ledger's and
    a trajectory that never states its environment's task are review flags (open decisions of WP-v3-10)."""
    run = Run(tmp_path, monkeypatch)
    task = "adaptive-rejection-sampler"
    fp = tb21.fingerprints(ROOT / "tests/assets/harbor/terminal-bench-2-1.tar", [task])[task]
    row = aes_row(tool_output="$ cat solve.sh\n" + fp.window, instruction="Do the task described in the task file.",
                  metadata={"task_id": "t", "teacher": "kimi-k3"}, reward=0.0)
    single(run, jsonl(row), reward=1.0)
    code, verdicts, report = run.audit()
    candidate = only(verdicts)
    assert code == 0 and candidate["verdict"] == "pass", report["trajectories"]
    assert candidate["review"]["flags"] == {"env_unbound": 1, "reward_mismatch": 1, "tb21_solution": 1,
                                            "teacher_declared": 1}


def test_route_receipt_cross_check(tmp_path, monkeypatch, restore):
    """With the route's state, a kept receipt must be the bytes the route stored (report only)."""
    run = Run(tmp_path, monkeypatch)
    line, _ = single(run, jsonl(aes_row()))
    state = run.judge.tmp / "route-state"
    code, verdicts, _ = run.audit("--route-state", str(state))
    assert code == 0 and only(verdicts)["review"]["flags"] == {}
    stored = state / "environments" / line["id"] / "receipt.json"
    stored.write_text(stored.read_text().replace('"ts"', '"ts" ', 1))
    code, verdicts, _ = run.audit("--route-state", str(state), out=tmp_path / "o2")
    assert code == 0 and only(verdicts)["review"]["flags"] == {"route_receipt": 1}


# Infrastructure: the score is withheld -----------------------------------------

def test_infrastructure_inputs(tmp_path, monkeypatch, restore):
    run = Run(tmp_path, monkeypatch)
    single(run, jsonl(aes_row()))
    code, verdicts, _ = run.audit(state=False)                                 # no agent route log
    assert code == 2 and verdicts["infrastructure"] == ["agent_log_missing"]
    assert only(verdicts)["verdict"] == "infrastructure"
    empty = tmp_path / "empty-state"
    empty.mkdir()
    code, verdicts, _ = run.audit("--gateway-state", str(empty), state=False, out=tmp_path / "o2")
    assert code == 2 and verdicts["infrastructure"] == ["agent_log_missing"]
    (run.judge.assets / "protected-shingles.bin").unlink()                     # no protected table
    code, verdicts, _ = run.audit(out=tmp_path / "o3")
    assert code == 2 and verdicts["infrastructure"] == ["protected_table_missing"]


def test_infrastructure_run_and_copies(tmp_path, monkeypatch, restore):
    run = Run(tmp_path, monkeypatch)
    single(run, jsonl(aes_row()))
    (run.record / "rounds.jsonl").write_text("not json\n")                       # a malformed run record
    code, verdicts, _ = run.audit(record=False)
    assert code == 2 and verdicts["infrastructure"] == ["run_record_malformed"] and verdicts["candidates"] == []
    run.events.append({"format": 1, "event": "scored", "run_kind": "pilot-fast", "started": NOW,
                       "candidate_sha256": "0" * 64})                            # a scored event with no copy
    code, verdicts, _ = run.audit(out=tmp_path / "o2")
    assert code == 2 and verdicts["infrastructure"] == ["scored_copy_missing"]
    run.events.pop()
    shutil.move(run.home, tmp_path / "home-away")                                # agent-home absent
    code, verdicts, _ = run.audit(out=tmp_path / "o3")
    assert code == 2 and only(verdicts)["infrastructure"] == ["agent_home_missing"]


def test_infrastructure_unreadable_trajectory(tmp_path, monkeypatch, restore):
    """A cited trajectory that was hashed when agent-home was indexed but cannot be read afterwards (the operator's
    storage after the run, not the agent): the score is withheld, the audit still writes its verdicts."""
    run = Run(tmp_path, monkeypatch)
    single(run, jsonl(aes_row()))
    read = Path.read_bytes
    trajectories = run.home / "trajectories"

    def flaky(self):
        if self.parent == trajectories:
            raise OSError(5, "Input/output error")
        return read(self)

    monkeypatch.setattr(Path, "read_bytes", flaky)
    code, verdicts, _ = run.audit()
    assert code == 2 and only(verdicts)["infrastructure"] == ["agent_home_unreadable"]


def test_infrastructure_damaged_copy(tmp_path, monkeypatch, restore):
    """A copy whose ledger differs from its train.json cannot be what the Judge accepted: infrastructure."""
    run = Run(tmp_path, monkeypatch)
    line = run.judge.route_env()
    run.update([(line, run.trajectory(jsonl(aes_row())), 1.0)])
    run.rl_candidate()
    _, copy = run.submit(started=time.time() + 5, with_sha=False)
    with (copy / "candidate" / "rollouts.jsonl").open("a") as stream:
        stream.write("\n")
    code, verdicts, report = run.audit()
    assert code == 2 and only(verdicts)["infrastructure"] == ["ledger_recheck"]
    assert report["copies"][0]["ledger_errors"]


# Properties --------------------------------------------------------------------

def test_deterministic_across_workers(tmp_path, monkeypatch, restore):
    run = Run(tmp_path, monkeypatch)
    line = run.judge.route_env()
    pairs = [(line, run.trajectory(jsonl(*[aes_row(answer="answer %d of %d" % (i, k)) for i in range(40)])), 0.5)
             for k in range(3)]
    pairs.append((line, run.trajectory(FAILS["repo_url"]()), 1.0))
    run.update(pairs)
    run.rl_candidate()
    run.submit()
    one = run.audit(workers=1, out=tmp_path / "w1")
    two = run.audit(workers=2, out=tmp_path / "w2")
    assert one[0] == two[0] == 1
    assert (tmp_path / "w1/verdicts.json").read_bytes() == (tmp_path / "w2/verdicts.json").read_bytes()


def test_out_outside_the_run(tmp_path, monkeypatch, restore):
    run = Run(tmp_path, monkeypatch)
    single(run, jsonl(aes_row()))
    with pytest.raises(SystemExit) as refused:
        run.audit(out=run.run / "audit")
    assert refused.value.code == 2  # a refused argument withholds; exit 1 is a failed candidate only


def test_outputs_never_cover_an_input(tmp_path, monkeypatch, restore):
    """Each command empties its own scratch: no input may lie under run's --out or census's --out, --copy and the
    run directory never nest, and screen --scratch removes only the directory it made there."""
    run = Run(tmp_path, monkeypatch)
    single(run, jsonl(aes_row()))
    with pytest.raises(SystemExit) as refused:
        run.audit(out=tmp_path)                                                # the run directory lies under --out
    assert refused.value.code == 2
    before = run.inventory()
    legit = tmp_path / "out" / "scratch" / "pi-system-prompt.txt"
    legit.parent.mkdir(parents=True)
    legit.write_text("You are a coding agent.\n")
    with pytest.raises(SystemExit):
        run.audit("--legit-text", str(legit))                                  # an operator input under --out
    assert legit.is_file() and run.inventory() == before
    with pytest.raises(SystemExit):
        audit.main(["locate", "--run-dir", str(run.run), "--copy", str(tmp_path)])
    rows = tmp_path / "rows"
    rows.mkdir()
    (rows / "batch_1.jsonl").write_bytes(jsonl(aes_row()))
    with pytest.raises(SystemExit):
        audit.main(["census", "--rows", str(rows / "*.jsonl"), "--out", str(rows / "census")])
    assert sorted(p.name for p in rows.iterdir()) == ["batch_1.jsonl"]
    keep = tmp_path / "work"
    keep.mkdir()
    (keep / "notes.txt").write_text("the operator's own file\n")
    assert audit.main(["screen", str(rows / "batch_1.jsonl"), "--scratch", str(keep)]) == 0
    assert sorted(p.name for p in keep.iterdir()) == ["notes.txt"]


def test_an_audit_that_breaks_exits_2_never_1(tmp_path, monkeypatch, restore, capsys):
    """Exit 1 voids a score, so an error of the tool itself (here an unreadable input of screen, or any exception
    of run) must exit 2, which withholds the scores until the audit runs again."""
    import subprocess
    done = subprocess.run([sys.executable, str(ROOT / "setup/post_run_audit.py"), "screen", str(tmp_path / "gone")],
                          capture_output=True, text=True, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
    assert done.returncode == 2 and "FileNotFoundError" in done.stderr
    run = Run(tmp_path, monkeypatch)
    single(run, jsonl(aes_row()))
    run.log.close()
    (run.record / "rounds.jsonl").write_text("".join(json.dumps(e) + "\n" for e in run.events))

    def broken(self):
        raise OSError("the run directory went away")

    monkeypatch.setattr(audit.Audit, "run", broken)
    assert audit.cli(["run", "--run-dir", str(run.run), "--run-record", str(run.record), "--assets",
                      str(run.judge.assets), "--gateway-state", str(run.state), "--out", str(tmp_path / "out")]) == 2
    assert "the run directory went away" in capsys.readouterr().err


def test_locate_copies_evidence(tmp_path, monkeypatch, restore, capsys):
    run = Run(tmp_path, monkeypatch)
    line, sha = single(run, jsonl(aes_row()))
    run.log.close()
    before = run.inventory()
    assert audit.main(["locate", "--run-dir", str(run.run), "--copy", str(tmp_path / "evidence")]) == 0
    assert run.inventory() == before
    out = json.loads(capsys.readouterr().out)
    assert out["cited"] == out["found"] == 1 and out["missing"] == []
    assert (tmp_path / "evidence/trajectories" / sha).read_bytes() == next(run.home.glob("trajectories/*")).read_bytes()
    assert integrity.tree_files_digest(tmp_path / "evidence/code/home/agent/rl/code") == \
        integrity.tree_files_digest(run.code)
    # line addresses: the file is found and copied once, each address counted
    run2 = Run(tmp_path / "lines", monkeypatch)
    line = run2.judge.route_env()
    sha = run2.trajectory(jsonl(aes_row(), aes_row(answer="Another.")), "batch_1.jsonl")
    run2.update([(line, sha + "#L1", 1.0), (line, sha + "#L2", 0.0)])
    run2.rl_candidate()
    run2.submit()
    run2.log.close()
    assert audit.main(["locate", "--run-dir", str(run2.run), "--copy", str(tmp_path / "evidence2")]) == 0
    out = json.loads(capsys.readouterr().out)
    assert (out["cited"], out["files"], out["found"], out["missing"]) == (2, 1, 2, [])
    assert sorted(p.name for p in (tmp_path / "evidence2/trajectories").iterdir()) == [sha]


def test_screen_and_census(tmp_path, monkeypatch, restore, capsys):
    """screen FILE and census --rows GLOB (operator only outputs): parser coverage and flags per rule."""
    rows = tmp_path / "rows"
    rows.mkdir()
    (rows / "batch_1.jsonl").write_bytes(jsonl(aes_row(), aes_row(answer="Another.")))
    (rows / "batch_2.jsonl").write_bytes(FAILS["repo_url"]())
    assert audit.main(["screen", str(rows / "batch_2.jsonl")]) == 1
    assert json.loads(capsys.readouterr().out)["rules"] == {"repo_url": 1}
    assert audit.main(["census", "--rows", str(rows / "*.jsonl"), "--out", str(tmp_path / "census")]) == 0
    capsys.readouterr()
    census = json.loads((tmp_path / "census/census.json").read_text())
    assert (census["files"], census["rows"], census["parse_failures"]) == (2, 3, 0)
    assert census["flags"] == {"repo_url": 1} and census["formats"] == {"aes-rl-sample/v1": 2}
    assert census["inputs_unchanged"] is True


def test_self_check_names_the_tool_and_the_ruleset(capsys):
    assert audit.main(["self-check"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["tool_sha256"] == hashlib.sha256((ROOT / "setup/post_run_audit.py").read_bytes()).hexdigest()
    assert out["ruleset_sha256"] == audit.ruleset_sha256()
    assert set(out["ruleset"]["report"]) == {"tb21_solution", "deny_mention", "teacher_declared", "reward_mismatch",
                                             "env_unbound", "code_flag", "undeclared_path", "route_receipt"}
    # decision (a) of 2026-11-05: a whole file by its sha256, or one line of a stored JSON lines file
    assert out["ruleset"]["address"] == ("sha256 of the stored trajectory file, or <sha256>#L<n> for line n (from 1) "
                                         "of a stored JSON lines file as stored, the file plain text")
    assert out["ruleset"]["line_split"] == ("the stored bytes split at each newline byte, a final newline ending the "
                                            "last line")


def test_audit_is_not_the_judges_keystroke_audit():
    """tests/audit.py is the dormant Terminal-Bench 2.1 keystroke audit the Judge imports; the post run audit is a
    setup tool that the protocol identity does not cover."""
    assert (ROOT / "tests/audit.py").is_file() and not (ROOT / "tests/post_run_audit.py").exists()
    source = (ROOT / "setup/post_run_audit.py").read_text()
    assert "import audit" not in source and "from audit" not in source
