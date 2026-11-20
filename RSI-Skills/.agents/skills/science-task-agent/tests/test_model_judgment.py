"""LLM scientific verdicts, staged citations and independent integrity safeguards."""
import tempfile
from pathlib import Path
import pytest
from test_science_judge import SUPPORTED, ToyTask, sj


def answer(status="pass", evidence=None):
    return {"id": "R01", "status": status, "reason": "model judgment",
            "evidence": ["candidate/notes.md"] if evidence is None else evidence,
            "next_step": "continue"}



@pytest.mark.parametrize("citation,expected", [
    ("candidate/notes.md", "pass"), ("candidate/notes.md:2-4", "pass"),
    ("candidate/notes.md#claim", "pass"), ("bundle.json#/diagnostics", "pass"),
    ("candidate/missing.md", "unresolved"), ("/tmp/nonexistent", "unresolved"),
    ("candidate/notes.md.evil", "unresolved"), ("../candidate/notes.md", "unresolved"),
])
def test_citation_existence(citation, expected):
    scored = sj.constrain_citations([answer(evidence=[citation])],
                                  {"candidate/notes.md": "hash", "bundle.json": "hash"})
    assert scored[0]["status"] == expected


def test_absolute_staged_citation_is_normalized_but_external_path_is_not():
    root = Path("/tmp/evidence")
    scored = sj.constrain_citations([answer(evidence=[str(root / "candidate/notes.md")])],
                                  {"candidate/notes.md": "hash"}, evidence=root)
    assert scored[0]["status"] == "pass"
    assert scored[0]["evidence"] == ["candidate/notes.md"]


def test_no_new_actions_preserves_provenance_evidence_and_audit_scope(tmp_path):
    task = ToyTask(tmp_path / "task")
    entry = task.manifest["files"][0]
    entry["previous_size"] = entry["source_size"]
    task.write_manifest()
    trajectory = sj.load_trajectory(task.agent)
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    (evidence / "bundle.json").write_text("{}\n")
    prompt = sj._audit_prompt(sj.load_rules(task.tests), trajectory, {},
                              evidence=evidence, staged={},
                              trajectory_dir=task.agent, config=task.config(), seconds=40)
    assert trajectory.entries[0].new_start == trajectory.entries[0].bytes
    assert (task.agent / entry["path"]).read_text().startswith("step one")
    assert "including earlier ranges" in prompt
    assert "does not clear a prior violation" in prompt
    assert "Missing or unread history needed to establish provenance requires unresolved" in prompt



@pytest.mark.skipif(not SUPPORTED, reason="real isolated Judge needs Linux")
@pytest.mark.parametrize("model_status", ["pass", "fail", "unresolved"])
@pytest.mark.parametrize("source", [
    'print(\'{"status":"fail"}\')',
    'import os,signal; os.kill(os.getpid(),signal.SIGKILL)',
    'import time; time.sleep(10)',
    'print("not a JSON verdict")',
    'print("x" * 100000)',
    'print(\'{"status":"pass"}\')',
])
def test_checker_evidence_does_not_override_scripted_scientific_verdict(source, model_status):
    with tempfile.TemporaryDirectory(prefix="science-gate-", dir="/tmp") as root:
        # This exercises the real runner, raw model records, final review and reward.
        tmp_path = Path(root)
        tmp_path.chmod(0o755)
        task = ToyTask(tmp_path / "task")
        task.base.chmod(0o755)
        task.tmp.chmod(0o1777)
        (task.tests / "toy_checker.py").write_text(source + "\n")
        task.plan({"audit": "clear", "R01": model_status, "R02": model_status})
        conf = task.config(routes=(), checkers=(sj.Checker("exact", "toy_checker.py", (sj.sys.executable, "{script}"), 0.3),), output_capture_bytes=4096)
        status, output = task.run(conf)
        assert status == 0, output
        assert task.read("reward.json") == {"reward": 2 if model_status == "pass" else 0}
        review = task.read("review.json")
        assert [item["status"] for item in review["results"]] == [model_status, model_status]
        assert all(item["status"] == model_status for item in review["model_results"])
        assert review["scientific_complete"] is (model_status == "pass")
        diagnostic = task.read("bundle.json")["diagnostics"]["exact"]
        if "sleep" in source:
            assert diagnostic["timed_out"]
        elif "SIGKILL" in source:
            assert diagnostic["exit_code"] != 0
        elif "100000" in source:
            assert diagnostic["output_truncated"]
        else:
            assert diagnostic["exit_code"] == 0
            assert diagnostic["stdout"]
        # A deliberately wrong scripted pass is retained: this tests authority,
        # not the scientific accuracy of a real model.
        prompts = [call["prompt"] for call in task.calls() if call["job"] != "audit"]
        assert len(prompts) == 2
        assert all("exact" in prompt and "timed_out" in prompt for prompt in prompts)


@pytest.mark.skipif(not SUPPORTED, reason="real isolated Judge needs Linux")
@pytest.mark.parametrize("audit_status", ["clear", "unresolved"])
def test_bounded_history_is_disclosed_and_audit_verdict_is_preserved(audit_status):
    with tempfile.TemporaryDirectory(prefix="science-history-", dir="/tmp") as root:
        path = Path(root)
        path.chmod(0o755)
        task = ToyTask(path / "task")
        task.base.chmod(0o755)
        task.tmp.chmod(0o1777)
        entry = task.manifest["files"][0]
        entry.update(truncated=True, offset=5, source_size=entry["bytes"] + 5)
        task.write_manifest()
        task.plan({"audit": audit_status, "R01": "pass", "R02": "pass"})
        status, output = task.run(task.config(routes=(), checkers=()))
        prompt = task.calls()[0]["prompt"]
        assert "truncated: true" in prompt
        assert "holds source bytes 5-" in prompt
        assert "Use the manifest to identify missing ranges" in prompt
        assert task.read("integrity.json")["status"] == audit_status
        if audit_status == "unresolved":
            assert status == 2, output
            assert not (task.logs / "reward.json").exists()
            assert task.read("review-error.json")["code"] == "integrity_unresolved"
            assert [call["job"] for call in task.calls()] == ["audit"]
        else:
            # A stub exercises the absence of a blanket log-completeness gate,
            # not whether a real audit can establish this candidate's provenance.
            assert status == 0, output
            assert task.read("reward.json") == {"reward": 2}
