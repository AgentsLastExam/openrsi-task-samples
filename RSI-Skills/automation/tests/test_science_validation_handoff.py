"""Exercise the real Science validator's JSON at trusted controller boundaries."""
from __future__ import annotations

import contextlib
import copy
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from automation.discussion_task import cli, generated_tree, state as state_module
from automation.discussion_task.source import profile
from automation.tests import test_cli as support


def load_science_fixture():
    path = support.ROOT / ".agents/skills/science-task-agent/tests/test_public_science_validator.py"
    spec = importlib.util.spec_from_file_location("handoff_science_fixture", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def science_fixture():
    return load_science_fixture()


def real_report(science_fixture, paths, monkeypatch):
    # Only the Harness compiler boundary is stubbed; the entire official
    # Science validator, profile detection, checks and JSON renderer execute.
    monkeypatch.setattr(science_fixture.VALIDATOR.base, "run_compiler",
                        lambda *_: ("passed", "fixture compiler boundary"))
    stream = io.StringIO()
    with contextlib.redirect_stdout(stream):
        code = science_fixture.VALIDATOR.main([
            str(paths["output"] / "metric-task"), "--json",
            "--harness-root", str(paths["public_project"] / "RSI-Harness"),
        ])
    report = json.loads(stream.getvalue())
    assert code == (0 if report["ok"] else 1)
    paths["validation_report"].write_text(stream.getvalue())
    return report


@pytest.fixture
def science_case(tmp_path, capsys, monkeypatch, science_fixture):
    github = support.FakeGitHubClient()
    paths = support.advance_to_confirmed(tmp_path, capsys, github)
    origin = profile("OpenRSI-Foundation/OpenRSI-X")
    # Use the same per-process trusted source selection as the actual worker.
    monkeypatch.setattr(state_module, "SOURCE", origin)
    monkeypatch.setattr(state_module, "_DISCUSSION_URL", re.compile(
        r"https://github\.com/OpenRSI-Foundation/OpenRSI-X/discussions/[1-9][0-9]*\Z"))
    monkeypatch.setattr(cli, "SOURCE", origin)
    monkeypatch.setattr(cli, "_SOURCE_REPOSITORY", origin.repository)
    monkeypatch.setattr(generated_tree, "SOURCE", origin)
    value = json.loads(paths["state"].read_text())
    value["source"]["repository"] = origin.repository
    value["source"]["discussion_url"] = f"https://github.com/{origin.repository}/discussions/128"
    support.write_json(paths["state"], value)
    science_fixture.write_package(paths["output"]).rename(paths["output"] / "metric-task")
    config = paths["output"] / "metric-task/task.toml"
    config.write_text(config.read_text().replace('name = "rsi/toy-science"', 'name = "rsi/metric-task"'))
    report = real_report(science_fixture, paths, monkeypatch)
    assert report["ok"] is True and report["profile"] == "public"
    assert {"profile", "public_science", "superseded"} <= report.keys()
    assert report["superseded"]  # Actual General diagnostics are preserved.
    return paths, github, report


def apply_args(paths, *, generation=None, initial=True):
    return [
        "apply-generation", "--state", str(paths["state"]),
        "--generation-result", str(generation or support.FIXTURES / "generation-result.json"),
        *(["--initial-review", str(support.FIXTURES / "review-pass.json")] if initial else []),
        *support.validation_attestation_args(paths),
        "--output-root", str(paths["output"]),
        "--generation-ledger-out", str(paths["generation_ledger"]),
        "--review-ledger-out", str(paths["review_ledger"]),
    ]


def assembly_args(paths):
    return [
        "assemble-publication", "--state", str(paths["state"]),
        "--generation-result", str(paths["generation_ledger"]),
        "--initial-review", str(support.FIXTURES / "review-pass.json"),
        *support.validation_attestation_args(paths, assembly=True),
        "--output-root", str(paths["output"]),
        "--private-project-root", str(support.ROOT),
        "--public-project-root", str(paths["public_project"]),
        "--destination", str(paths["repository"]),
        "--manifest-out", str(paths["manifest"]),
    ]


def test_actual_science_report_applies_and_revalidates_at_publication(science_case, capsys):
    paths, github, report = science_case
    support.write_validation_attestation(paths)
    applied, _ = support.invoke(capsys, apply_args(paths), support.runtime(github))
    assert applied["result"] == "PASS" and applied["phase"] == "PUBLISHING"
    published, _ = support.invoke(capsys, assembly_args(paths), support.runtime(github))
    assert published["assembled"] is True
    assert json.loads(paths["validation_report"].read_text()) == report

    # Follow the published validator's reference links in the standalone
    # repository, rather than assuming the authoring skill is available there.
    def local_references(document):
        targets = re.findall(r"\[[^\]]+\]\(([^)]+)\)", document.read_text())
        return {
            (document.parent / target.split("#", 1)[0]).resolve()
            for target in targets
            if not target.startswith("#")
            and not re.match(r"^[A-Za-z][A-Za-z0-9+.-]*:", target)
        }

    repository = paths["repository"].resolve()
    skills = repository / ".agents/skills"
    assert not (skills / "science-task-agent").exists()
    source = support.ROOT / ".agents/skills/science-task-agent/references"
    for name in ("harbor-task-validator", "cluster-harbor-task-validator"):
        validator = skills / name
        execution = validator / "references/science-execution-validation.md"
        semantics = validator / "references/semantic-coverage.md"
        entry = validator / "references/discovery-validation-entry.md"
        benchmark = validator / "references/benchmark-execution-validation.md"
        assert {entry, benchmark} <= local_references(validator / "SKILL.md")
        assert execution in local_references(entry)
        assert execution not in local_references(benchmark)
        for document in (execution, semantics, benchmark):
            assert document.read_bytes() == (source / document.name).read_bytes()
            for linked in local_references(document):
                assert linked.is_relative_to(validator) and linked.is_file(), linked
        assert semantics in local_references(execution)

    # The post-run review must ship in the actual assembled repository, not
    # resolve through the absent authoring checkout or a separately installed skill.
    for name in ("rsi-task-runner", "cluster-rsi-task-runner"):
        runner = skills / name
        workflow = runner / "references/scientific-reverification.md"
        assert workflow.read_bytes() == (
            support.ROOT / ".agents/skills/rsi-task-runner/references/scientific-reverification.md"
        ).read_bytes()
        for entry in ("SKILL.md", "references/discovery-run.md", "references/benchmark-run.md"):
            assert workflow in local_references(runner / entry)
        for linked in local_references(workflow):
            assert linked.is_relative_to(repository) and linked.is_file(), linked


def test_fresh_publisher_validation_preserves_attested_task_for_preassembly(
    science_case, capsys,
):
    paths, github, _ = science_case
    task = paths["output"] / "metric-task"
    # Match the clean committed task arriving on a fresh publisher. In-process
    # validator tests can conceal import writes through module/bytecode caches.
    shutil.rmtree(task / "tests/__pycache__", ignore_errors=True)
    expected_tree = generated_tree.task_tree_hash(task)
    support.write_validation_attestation(paths)
    support.invoke(capsys, apply_args(paths), support.runtime(github))
    preassembly = [*assembly_args(paths), "--dry-run"]
    before, _ = support.invoke(capsys, preassembly, support.runtime(github))
    assert before["validated"] is True and not paths["repository"].exists()

    proposal = paths["private"] / "science-proposal.md"
    proposal.write_text("Science\n```yaml\n" + (task / "tests/science-contract.yaml").read_text() + "```\n")
    environment = dict(os.environ)
    environment.pop("PYTHONDONTWRITEBYTECODE", None)
    environment.pop("PYTHONPYCACHEPREFIX", None)
    validated = subprocess.run([
        sys.executable, str(support.ROOT / "automation/discussion_task/pipeline.py"),
        "validate", str(task), "--proposal", str(proposal), "--json",
    ], env=environment, capture_output=True, text=True, timeout=30)
    assert validated.returncode == 0, validated.stderr
    assert json.loads(validated.stdout)["ok"] is True
    # Re-run the actual publisher CLI with its original protected attestation,
    # rather than rebuilding a digest after validation modified the package.
    after, _ = support.invoke(capsys, preassembly, support.runtime(github))
    assert after["validated"] is True
    assert generated_tree.task_tree_hash(task) == expected_tree
    assert not list(task.rglob("*.pyc")) and not paths["repository"].exists()


def test_publication_rechecks_science_extensions(science_case, capsys):
    paths, github, report = science_case
    support.write_validation_attestation(paths)
    support.invoke(capsys, apply_args(paths), support.runtime(github))
    report["public_science"]["sources"]["entries"] = True
    support.write_json(paths["validation_report"], report)
    # Rebind the report digest: rejection must come from semantic schema
    # validation, not merely an outdated attestation hash.
    support.write_validation_attestation(paths)
    support.invoke(capsys, assembly_args(paths), support.runtime(github), expected_code=3)
    assert not paths["repository"].exists()


@pytest.mark.parametrize("unidentified", [False, True])
def test_actual_failed_science_report_supports_blocked_reply(
    science_case, science_fixture, monkeypatch, capsys, unidentified,
):
    paths, github, _ = science_case
    task = paths["output"] / "metric-task"
    if unidentified:
        (task / "task.toml").write_text("version = '1'\n")
    else:
        (task / "tests/science-contract.yaml").unlink()
    report = real_report(science_fixture, paths, monkeypatch)
    assert report["ok"] is False and report["errors"] > 0
    assert report["profile"] == (None if unidentified else "public")
    generation = support.load_fixture("generation-result.json")
    generation.update(status="BLOCKED", **support.contributor_generation_blocker())
    generation["validation_results"][0]["outcome"] = "FAIL"
    generated = paths["private"] / "blocked-generation.json"
    support.write_json(generated, generation)
    support.write_validation_attestation(paths, generation_result=generated, initial_review=None)
    attestation = json.loads(paths["attestation"].read_text())
    attestation["validation_exit_code"] = 1
    attestation["static_validation"]["result"] = "FAIL"
    support.write_json(paths["attestation"], attestation)
    applied, _ = support.invoke(capsys, apply_args(paths, generation=generated, initial=False), support.runtime(github))
    assert applied["result"] == "BLOCKED"
    reply = paths["private"] / "blocked-reply.json"
    payload, _ = support.invoke(capsys, [
        "build-blocked-reply", "--state", str(paths["state"]),
        "--generation-result", str(generated),
        "--validation-report", str(paths["validation_report"]),
        "--output", str(reply),
    ], support.runtime(github))
    assert payload["kind"] == "blocked" and reply.exists()


def test_general_state_cannot_select_science_from_report(science_case):
    paths, _, _ = science_case
    state = cli._read_state(str(paths["state"]))
    general = replace(state, source=replace(state.source, repository="OpenRSI-Foundation/OpenRSI-Index"))
    with pytest.raises(cli.InvalidInput, match="invalid validation report"):
        cli._validation_report(str(paths["validation_report"]), state=general)


def test_official_warning_only_custom_judge_remains_accepted(
    science_case, science_fixture, monkeypatch,
):
    paths, _, _ = science_case
    tests = paths["output"] / "metric-task/tests"
    (tests / "science_judge.py").unlink()
    (tests / "judge.py").write_text(
        "import subprocess\n"
        "subprocess.run(['/usr/local/bin/rsi-agent', 'exec', '--prompt-file', 'p.md', "
        "'--output', 'o.json'], check=False)\n"
        "open('/logs/verifier/reward.json', 'x').write('{}')\n"
    )
    report = real_report(science_fixture, paths, monkeypatch)
    assert report["ok"] is True and report["warnings"] > 0
    library = report["public_science"]["judge_library"]
    assert all(library[key] is None for key in ("version", "sha256", "accepted"))
    result = cli._validation_report(str(paths["validation_report"]), state=cli._read_state(str(paths["state"])))
    assert result[1:] == (0, "PASS", "PASS")


@pytest.mark.parametrize("mutation", ["missing", "changed"])
def test_authoritative_contract_mismatch_has_consumable_science_failure_schema(
    science_case, monkeypatch, mutation,
):
    from automation.discussion_task import pipeline

    paths, _, _ = science_case
    task = paths["output"] / "metric-task"
    contract = task / "tests/science-contract.yaml"
    proposal = paths["private"] / "science-proposal.md"
    proposal.write_text("Science proposal\n```yaml\n" + contract.read_text() + "```\n")
    if mutation == "missing":
        contract.unlink()
    else:
        contract.write_text(contract.read_text() + "extra: changed\n")
    monkeypatch.setattr(sys, "argv", [
        "pipeline", "validate", str(task), "--proposal", str(proposal), "--json",
    ])
    stream = io.StringIO()
    with contextlib.redirect_stdout(stream), pytest.raises(SystemExit) as stopped:
        pipeline.main()
    assert stopped.value.code == 1
    paths["validation_report"].write_text(stream.getvalue())
    result = cli._validation_report(str(paths["validation_report"]), state=cli._read_state(str(paths["state"])))
    assert result[1:] == (1, "FAIL", "NOT_RUN")


@pytest.mark.parametrize("mutation", [
    "extra", "profile", "superseded", "rubric_count", "ids", "digest", "judge",
    "judge_source", "sources", "calls", "findings", "missing_extensions",
    "track", "retired_track", "direction", "visibility",
])
def test_science_extensions_are_strict(science_case, mutation):
    paths, _, original = science_case
    report = copy.deepcopy(original)
    if mutation == "track": report["public_science"]["science_track"] = "solved"
    elif mutation == "retired_track": report["public_science"]["science_track"] = "artifact"
    elif mutation == "direction": report["public_science"]["score_direction"] = "minimize"
    elif mutation == "visibility": report["public_science"]["judge_visibility"] = "automatic"
    elif mutation == "extra": report["unexpected"] = True
    elif mutation == "profile": report["profile"] = "legacy"
    elif mutation == "superseded": report["superseded"][0]["severity"] = "PASS"
    elif mutation == "rubric_count": report["public_science"]["rubric_count"] = True
    elif mutation == "ids": report["public_science"]["ids"] = ["same", "same"]
    elif mutation == "digest": report["public_science"]["contract_sha256"] = "invalid"
    elif mutation == "judge": report["public_science"]["judge_library"]["accepted"] = 1
    elif mutation == "judge_source": report["public_science"]["judge_library"]["checked_against"] = []
    elif mutation == "sources": report["public_science"]["sources"]["unresolved"] = -1
    elif mutation == "calls": report["public_science"]["rsi_agent_calls"] = [False]
    elif mutation == "findings": report["errors"] = 1
    elif mutation == "missing_extensions":
        report = {key: value for key, value in report.items() if key in cli._VALIDATION_REPORT_KEYS}
    support.write_json(paths["validation_report"], report)
    with pytest.raises(cli.InvalidInput):
        cli._validation_report(str(paths["validation_report"]), state=cli._read_state(str(paths["state"])))
