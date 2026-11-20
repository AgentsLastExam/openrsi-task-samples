from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from automation.discussion_task.generated_tree import (
    CLUSTER_BUNDLED_SKILLS,
    assemble_repository,
    manifest_skill_hashes,
    task_tree_hash,
)
from automation.tests.test_generated_tree import make_output, successful_state

ROOT = Path(__file__).resolve().parents[2]


def test_actual_harness_and_skills_can_be_assembled_for_publication(tmp_path):
    configured = os.environ.get("RSI_PUBLIC_CHECKOUT")
    public = Path(configured) if configured else ROOT.parent / "OpenRSI-Index"
    if not (public / "RSI-Harness").is_dir():
        if configured:
            pytest.fail("RSI_PUBLIC_CHECKOUT must contain the real RSI-Harness checkout")
        pytest.skip("publication compatibility requires an Index checkout")
    source = tmp_path / "public-source"
    source.mkdir()
    archive = subprocess.run(
        ["git", "-C", str(public), "archive", "HEAD", "RSI-Harness"],
        check=True, capture_output=True,
    )
    subprocess.run(["tar", "-x", "-C", str(source)], input=archive.stdout, check=True)
    destination = tmp_path / "repository"

    manifest = assemble_repository(
        make_output(tmp_path), "safe-task", ROOT, destination,
        public_project_root=source,
        state=successful_state(),
        static_validation="PASS",
        compiler_validation="PASS",
        validation_attestation_sha256="d" * 64,
        initial_review_decision="PASS",
        rereview_decision=None,
        correction_count=0,
    )

    for name, digest in manifest_skill_hashes(manifest).items():
        relative = Path(".agents/skills") / name
        assert task_tree_hash(ROOT / relative) == digest
        assert task_tree_hash(destination / relative) == digest
    assert task_tree_hash(source / "RSI-Harness") == manifest.harness_tree_sha256
    assert task_tree_hash(destination / "RSI-Harness") == manifest.harness_tree_sha256
    assert (destination / "README.md").is_file()
    assert (destination / "safe-task/task.toml").is_file()
    assert (destination / ".rsi/provenance.json").is_file()
    assert not (destination / "RSI-Harness/.venv").exists()
    for name in CLUSTER_BUNDLED_SKILLS:
        skill = destination / ".agents/skills" / name
        for script in ("preflight_task.py", "publish_cluster_logs.py"):
            result = subprocess.run(
                [sys.executable, "-B", str(skill / "scripts" / script), "--help"],
                cwd=tmp_path,
                capture_output=True,
                text=True,
                timeout=30,
            )
            assert result.returncode == 0, result.stderr
        assert task_tree_hash(skill) == manifest_skill_hashes(manifest)[name]


def test_ci_runs_before_merge_and_covers_all_publication_inputs():
    text = (ROOT / ".github/workflows/discussion-automation-checks.yml").read_text()
    workflow = yaml.load(text, Loader=yaml.BaseLoader)
    assert "pull_request" in workflow["on"]
    assert "paths" not in (workflow["on"]["pull_request"] or {})
    assert ".agents/skills/**" in workflow["on"]["push"]["paths"]
    assert "rubrics/**" in workflow["on"]["push"]["paths"]
    assert "secrets." not in text
    test = next(
        step for step in workflow["jobs"]["test"]["steps"]
        if "python -m pytest automation/tests" in step.get("run", "")
    )
    assert test["env"]["RSI_PUBLIC_CHECKOUT"] == "${{ github.workspace }}/source-checkout"
    assert "tests/**" in workflow["on"]["push"]["paths"]
    skills = next(
        step for step in workflow["jobs"]["test"]["steps"]
        if "python -m pytest tests" in step.get("run", "")
    )
    assert skills["env"]["RSI_HARNESS_ROOT"] == "${{ github.workspace }}/source-checkout/RSI-Harness"
