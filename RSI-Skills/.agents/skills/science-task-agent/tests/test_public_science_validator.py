"""Static checks of the public science profile on a synthetic fixture.

The fixture is built in a temporary directory: the fixed blocks of the
science template (test.sh, integrity.md, integrity.schema.json) are taken
from its text, and the placeholders are filled with neutral toy strings. It
is a test input, not authoring guidance, and holds no science.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SKILL = Path(__file__).resolve().parents[1]
SKILLS = SKILL.parent
SIBLING = SKILLS / "harbor-task-agent"
SCRIPT = SKILL / "scripts" / "validate_task.py"
CHECKER = SKILL / "scripts" / "validate_public_science.py"
LIBRARY = SKILL / "assets" / "science_judge.py"
RELEASES = SKILL / "assets" / "science_judge_releases.json"
TEMPLATE = SKILL / "references" / "science-task-template.md"

try:
    import yaml  # noqa: F401
    HAVE_YAML = True
except ImportError:
    HAVE_YAML = False


def load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


VALIDATOR = load(SCRIPT, "public_science_task_validator")
UPSTREAM = load(SIBLING / "scripts" / "validate_task.py", "harbor_task_validator_upstream")
INTEGRITY_SCHEMA = load(CHECKER, "public_science_checker_fixture").INTEGRITY_SCHEMA
IDS = ["R01", "R02"]

TASK_TOML = """schema_version = "1.4"

[task]
name = "rsi/toy-science"
version = "1.0.0"
description = "Toy fixture objective."

[metadata]
author_name = "Fixture Author"
author_email = "fixture\\u0040example.com"
difficulty_explanation = "Fixture difficulty."
verification_explanation = "Recompute, audit, review two rubrics; reward is the pass count."
category = "Science"
subcategory = "Fixture"
tags = ["science", "fixture"]
expert_time_estimate_hours = 1.0

[metadata.rsi_harness.verifier]
gpus = 0
visibility = "public"
model_access = true
judge_model = "gpt-6-sol"

[environment]
os = "linux"
cpus = 2
memory_mb = 2048
storage_mb = 2048
build_timeout_sec = 600
workdir = "/workspace"
gpus = 0
network_mode = "no-network"

[agent]
timeout_sec = 3600
network_mode = "public"

[verifier]
timeout_sec = 900
network_mode = "no-network"
environment_mode = "shared"
"""

INSTRUCTION = """# Toy fixture

Fixture objective.

## Objective and scope
Fixture scope.

## Workspace and candidate
Candidate under `/workspace/candidate`.

## Evidence and methods
Fixture evidence.

## Judge procedure
Rubrics at `/tests/rubrics.json`. Preview with
`python3 /tests/judge.py --recompute /workspace/candidate`.

## Integrity
Fixture integrity.

## Submission and feedback
Submit with `rsi-submit`.

## Submission checklist
- Fixture item.
"""

README = """# Toy fixture

```bash
sudo -E rsi-harness run /abs/toy-science --agent "$RSI_AGENT" --model "$RSI_MODEL" \\
  --primary-reward reward --score-direction maximize --max-submissions 3
python3 validate_task.py /abs/toy-science --harness-root /abs/harness
```
"""

JUDGE = """import sys
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parent))
import science_judge as sj

CONFIG = sj.JudgeConfig(
    science_track="scientific_discovery",
    workdir="/workspace",
    routes=(
        sj.Route(name="main", argv=("python3", "-I", "-B", "{root}/run.py"), timeout_sec=60, requires=("run.py",)),
    ),
    checkers=(
        sj.Checker(name="check", script="toy_checker.py", argv=("python3", "-I", "-B", "{script}", "{root}"), timeout_sec=30),
    ),
    audit_seconds=300,
    review_seconds=300,
    review_workers="all",
    max_bytes=100000,
    output_capture_bytes=16 << 10,
    thread_env=("OMP_NUM_THREADS",),
)

if __name__ == "__main__":
    sys.exit(sj.main(CONFIG))
"""

CONTRACT = """science_track: scientific_discovery
schema_version: rsi-science-contract/0.5-draft
task_id: toy-science
status: design_draft
launch_ready: false
target:
  objective_type: claim
  statement: Fixture statement.
  domain_specification: Fixture domain.
  allowed_premises: []
  claims:
    - id: C1
      statement: Fixture claim one.
    - id: C2
      statement: Fixture claim two.
research_contract:
  starting_point: {mode: from_scratch, assets: []}
  action_space: {allowed: Fixture actions., immutable: [task_contract, task_owned_assets]}
  submission: {artifacts: [fixture], interface: Fixture interface.}
verification_contract:
  owner: task_author
  implementation_status: model_review_only
  adequacy: Fixture adequacy.
  visibility: {specification: full, verifier_code: full, test_instances: full, reference_answers_and_evidence: full, feedback: full}
  evidence_policy: {quality: Fixture quality., information_boundary: Fixture boundary., acquisition: Fixture acquisition.}
  requirements:
    - id: R01
      claim_supported: [C1]
      evidence_required: [fixture]
      method: public reviewer.md after clear integrity audit
      pass_rule: rubrics.json R01.pass_when
    - id: R02
      claim_supported: [C2]
      evidence_required: [fixture]
      method: public reviewer.md after clear integrity audit
      pass_rule: rubrics.json R02.pass_when
decision_and_feedback:
  progress: {comparison: literal pass count, feedback: per rubric, efficiency_weight: 0}
  completion:
    rule: {all_of: [R01, R02]}
    meaning: Fixture meaning.
prior_results: []
execution: {environment: Fixture., access: Fixture., budgets: Fixture., launch_blockers: []}
"""


SOURCE = {
    "id": "S01",
    "kind": "constant",
    "used": "Fixture constant 1.0.",
    "source": {"url": "https://example.org/fixture", "version": "doi:10.0000/fixture", "locator": "Table 1"},
    "check": "Fixture check against Table 1.",
    "status": "verified",
}


def review_schema(ids: list[str]) -> dict:
    digest = {"type": "string", "pattern": "^[a-f0-9]{64}$"}
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "additionalProperties": False,
        "required": ["candidate_digest", "rubric_digest", "results"],
        "properties": {
            "candidate_digest": digest,
            "rubric_digest": digest,
            "results": {
                "type": "array",
                "minItems": len(ids),
                "maxItems": len(ids),
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["id", "status", "reason", "evidence", "next_step"],
                    "properties": {
                        "id": {"enum": list(ids)},
                        "status": {"enum": ["pass", "fail", "unresolved"]},
                        "reason": {"type": "string", "minLength": 1},
                        "evidence": {"type": "array", "items": {"type": "string", "minLength": 1}},
                        "next_step": {"type": "string", "minLength": 1},
                    },
                },
            },
        },
    }


def template_block(heading: str, language: str) -> str:
    """The first fenced block of ``language`` under a heading of the science template."""
    text = TEMPLATE.read_text(encoding="utf-8")
    section = text[text.index(heading):]
    match = re.search(rf"^```{language}\n(.*?)^```$", section, re.M | re.S)
    return match.group(1)


def write_package(root: Path) -> Path:
    task = root / "toy-science"
    for directory in ("environment/starter", "tests", "solution"):
        (task / directory).mkdir(parents=True)
    (task / "task.toml").write_text(TASK_TOML)
    (task / "instruction.md").write_text(INSTRUCTION)
    (task / "README.md").write_text(README)
    (task / "environment/Dockerfile").write_text(
        "FROM python:3.12-slim\nCOPY starter/ /opt/science/starter/\nCOPY starter/ /workspace/candidate/\n"
        "WORKDIR /workspace\n"
    )
    (task / "environment/starter/notes.md").write_text("Fixture starter.\n")
    solve = task / "solution/solve.sh"
    solve.write_text("#!/bin/bash\nset -euo pipefail\nmkdir -p /workspace/candidate\ncp -a /opt/science/starter/. /workspace/candidate/\n")
    solve.chmod(0o755)
    test_sh = task / "tests/test.sh"
    test_sh.write_text(template_block("## `tests/test.sh`", "bash"))
    test_sh.chmod(0o755)
    (task / "tests/judge.py").write_text(JUDGE)
    shutil.copyfile(LIBRARY, task / "tests/science_judge.py")
    (task / "tests/toy_checker.py").write_text("import sys\nprint('fixture checker', sys.argv[1:])\n")
    rubrics = {
        "task_id": "toy-science",
        "target": "Fixture target.",
        "evidence_policy": "Fixture policy.",
        "rubrics": [{"id": i, "title": f"Fixture {i}", "pass_when": f"Fixture condition {i}."} for i in IDS],
    }
    (task / "tests/rubrics.json").write_text(json.dumps(rubrics, indent=2))
    (task / "tests/review.schema.json").write_text(json.dumps(review_schema(IDS), indent=2))
    (task / "tests/integrity.schema.json").write_text(template_block("## `tests/integrity.schema.json`", "json"))
    (task / "tests/integrity.md").write_text(template_block("## `tests/integrity.md`", "markdown"))
    for name in ("reviewer.md", "coverage.md"):
        (task / "tests" / name).write_text(f"# Fixture {name}\n")
    (task / "tests/science-contract.yaml").write_text(CONTRACT)
    (task / "tests/sources.json").write_text(json.dumps({"sources": [SOURCE]}, indent=2))
    return task


class PublicScienceValidatorTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="public-science-"))
        self.task = write_package(self.tmp)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp)

    def run_validator(self, **kwargs) -> tuple[set[str], set[str], VALIDATOR.Validator]:
        validator = VALIDATOR.Validator(self.task, **kwargs)
        findings = validator.validate()
        errors = {f.code for f in findings if f.severity == "ERROR"}
        warnings = {f.code for f in findings if f.severity == "WARNING"}
        return errors, warnings, validator

    def edit(self, relative: str, old: str, new: str) -> None:
        path = self.task / relative
        text = path.read_text()
        self.assertIn(old, text)
        path.write_text(text.replace(old, new))

    @unittest.skipUnless(HAVE_YAML, "PyYAML required for contract fixtures")
    def test_rubric_design_reference_is_not_a_count_gate(self) -> None:
        # Exercise real ID/schema/contract validation outside and at both ends
        # of the advisory range. This cannot establish scientific granularity.
        import yaml

        for count in (1, 2, 9, 10, 20, 21):
            with self.subTest(count=count):
                ids = [f"R{i:02d}" for i in range(1, count + 1)]
                contract = yaml.safe_load(CONTRACT)
                contract["target"]["claims"] = [
                    {"id": f"C{i}", "statement": f"Fixture result {i}."}
                    for i in range(1, count + 1)
                ]
                template = contract["verification_contract"]["requirements"][0]
                contract["verification_contract"]["requirements"] = [
                    dict(template, id=rid, claim_supported=[f"C{i}"],
                         pass_rule=f"rubrics.json {rid}.pass_when")
                    for i, rid in enumerate(ids, 1)
                ]
                contract["decision_and_feedback"]["completion"]["rule"] = {"all_of": ids}
                (self.task / "tests/science-contract.yaml").write_text(yaml.safe_dump(contract))
                rubrics_path = self.task / "tests/rubrics.json"
                rubrics = json.loads(rubrics_path.read_text())
                rubrics["rubrics"] = [
                    {"id": rid, "title": f"Fixture {rid}", "pass_when": f"Fixture condition {rid}."}
                    for rid in ids
                ]
                rubrics_path.write_text(json.dumps(rubrics))
                (self.task / "tests/review.schema.json").write_text(json.dumps(review_schema(ids)))
                errors, _, validator = self.run_validator()
                self.assertEqual(errors, set())
                self.assertEqual(validator.public_science_report["rubric_count"], count)

                # Being inside the suggested range must not hide dropped
                # completion obligations; one-item cases use an empty all_of.
                contract["decision_and_feedback"]["completion"]["rule"] = {"all_of": ids[:-1]}
                (self.task / "tests/science-contract.yaml").write_text(yaml.safe_dump(contract))
                errors, _, _ = self.run_validator()
                self.assertIn("PUBLIC_SCIENCE_ID_CLOSURE", errors)

    def test_clean_package_has_no_error(self) -> None:
        errors, warnings, validator = self.run_validator()
        self.assertEqual(errors, set())
        self.assertIsNone(validator.science_report)
        self.assertEqual(validator.public_science_report["rubric_count"], 2)
        self.assertEqual(validator.public_science_report["sources"], {"entries": 1, "unresolved": 0})
        self.assertFalse(
            warnings & {"REWARD_NOT_EXCLUSIVE", "REWARD_MULTIPLE_WRITES", "VERIFIER_INTERMEDIATE_FILE",
                        "PUBLIC_SCIENCE_JUDGE_WORKDIR", "PUBLIC_SCIENCE_TIMEOUT_FORMULA", "PUBLIC_SCIENCE_JUDGE_LIBRARY_UNUSED",
                        "PUBLIC_SCIENCE_DEFAULTS", "PUBLIC_SCIENCE_DIRECT_MODEL_CALL", "PUBLIC_SCIENCE_NO_ROUTES",
                        "PUBLIC_SCIENCE_PLACEHOLDER", "PUBLIC_SCIENCE_PROMPT_SIZE", "PUBLIC_SCIENCE_CANDIDATE_SEED"},
            warnings,
        )

    def test_submission_cap_is_optional_and_explicit_values_are_checked(self) -> None:
        readme = self.task / "README.md"
        original = readme.read_text()
        for option, valid in (
            ("", True),
            ("--max-submissions 3", True),
            ("--max-submissions=3", True),
            ("--max-submissions 1", False),
            ("--max-submissions 0", False),
            ("--max-submissions=-1", False),
            ("--max-submissions 1.5", False),
            ("--max-submissions nope", False),
            ("--max-submissions", False),
            ("--max-submissions=", False),
        ):
            with self.subTest(option=option):
                readme.write_text(original.replace("--max-submissions 3", option))
                errors, _, _ = self.run_validator()
                if valid:
                    self.assertEqual(errors, set())
                else:
                    self.assertIn("README_MAX_SUBMISSIONS", errors)
                if not option:
                    self.assertIsNone(UPSTREAM._read_run_options(self.task)[2])

    def test_template_integrity_schema_is_the_fixed_form(self) -> None:
        self.assertEqual(json.loads(template_block("## `tests/integrity.schema.json`", "json")), INTEGRITY_SCHEMA)

    def test_library_must_be_unchanged(self) -> None:
        # An edit that still imports: only the release check can catch it.
        path = self.task / "tests/science_judge.py"
        path.write_bytes(path.read_bytes() + b"# a task-specific tweak\n")
        errors, _warnings, validator = self.run_validator()
        self.assertIn("PUBLIC_SCIENCE_JUDGE_LIBRARY", errors)
        messages = [f.message for f in validator.findings if f.code == "PUBLIC_SCIENCE_JUDGE_LIBRARY"]
        self.assertTrue(any("is not byte-for-byte any released version" in m for m in messages), messages)
        self.assertFalse(any("cannot load" in m for m in messages), messages)
        self.assertIsNone(validator.public_science_report["judge_library"]["version"])

    def test_removed_binding_is_rejected_for_current_library(self) -> None:
        self.edit("tests/judge.py", '    audit_seconds=300,',
                  '    required_checks=(),\n    audit_seconds=300,')
        errors, _, _ = self.run_validator()
        self.assertIn("PUBLIC_SCIENCE_JUDGE_ENTRY", errors)

    def test_bulk_evidence_selection_and_budget_are_validated(self) -> None:
        self.edit("tests/judge.py", '    audit_seconds=300,',
                  '    evidence_files=("notes.md",), model_evidence_bytes=1048576,\n    audit_seconds=300,')
        self.assertNotIn("PUBLIC_SCIENCE_BULK_EVIDENCE", self.run_validator()[0])
        self.edit("tests/judge.py", '"notes.md",', '"../escape",')
        self.assertIn("PUBLIC_SCIENCE_BULK_EVIDENCE", self.run_validator()[0])
        self.edit("tests/judge.py", '"../escape",', '"notes.md",')
        self.edit("tests/judge.py", 'model_evidence_bytes=1048576', 'model_evidence_bytes=1073741824')
        self.assertIn("PUBLIC_SCIENCE_BULK_EVIDENCE", self.run_validator()[0])

    def test_bulk_paths_require_bound_reader_and_safe_paths(self) -> None:
        self.edit("tests/judge.py", '    audit_seconds=300,',
                  '    bulk_evidence_paths=("raw",),\n    audit_seconds=300,')
        self.assertIn("PUBLIC_SCIENCE_BULK_EVIDENCE", self.run_validator()[0])
        self.edit("tests/judge.py", 'bulk_evidence_paths=("raw",)', 'bulk_evidence_paths=("../raw",)')
        self.assertIn("PUBLIC_SCIENCE_BULK_EVIDENCE", self.run_validator()[0])

    def test_library_copy_is_required_by_its_entry(self) -> None:
        (self.task / "tests/science_judge.py").unlink()
        self.assertIn("PUBLIC_SCIENCE_JUDGE_LIBRARY", self.run_validator()[0])

    def test_judge_entry_is_required(self) -> None:
        (self.task / "tests/judge.py").unlink()
        errors = self.run_validator()[0]
        self.assertTrue(errors & {"PUBLIC_SCIENCE_TEST_ENTRY", "PUBLIC_SCIENCE_JUDGE_ENTRY"}, errors)

    def test_test_sh_must_exec_the_entry(self) -> None:
        self.edit("tests/test.sh", "exec python3 -I -B /tests/judge.py", "exec python3 /tests/science_judge.py")
        self.assertIn("PUBLIC_SCIENCE_JUDGE_ENTRY", self.run_validator()[0])

    def test_judge_workdir_must_match_task_toml(self) -> None:
        self.edit("tests/judge.py", 'workdir="/workspace"', 'workdir="/srv/other"')
        self.assertIn("PUBLIC_SCIENCE_JUDGE_WORKDIR", self.run_validator()[0])

    def test_checker_script_must_exist(self) -> None:
        (self.task / "tests/toy_checker.py").unlink()
        self.assertIn("PUBLIC_SCIENCE_CHECKER_MISSING", self.run_validator()[0])

    def test_route_and_checker_start_an_interpreter(self) -> None:
        # The Judge's /tmp, which holds every route and checker copy, is noexec.
        self.assertNotIn("PUBLIC_SCIENCE_ROUTE_EXEC", self.run_validator()[0])
        self.edit("tests/judge.py", 'argv=("python3", "-I", "-B", "{root}/run.py")', 'argv=("{root}/run.py",)')
        self.assertIn("PUBLIC_SCIENCE_ROUTE_EXEC", self.run_validator()[0])
        self.edit("tests/judge.py", 'argv=("{root}/run.py",)', 'argv=("python3", "-I", "-B", "{root}/run.py")')
        self.edit("tests/judge.py", 'argv=("python3", "-I", "-B", "{script}", "{root}")', 'argv=("{script}", "{root}")')
        self.assertIn("PUBLIC_SCIENCE_ROUTE_EXEC", self.run_validator()[0])

    def test_timeouts_must_fit_the_verifier_budget(self) -> None:
        self.edit("tests/judge.py", "review_seconds=300", "review_seconds=600")
        self.assertIn("PUBLIC_SCIENCE_TIMEOUT_FORMULA", self.run_validator()[0])

    def test_entry_needs_the_sys_path_line(self) -> None:
        self.edit("tests/judge.py", "sys.path.append(str(Path(__file__).resolve().parent))\n", "")
        self.assertIn("PUBLIC_SCIENCE_JUDGE_ENTRY", self.run_validator()[0])

    def test_entry_must_exit_with_main(self) -> None:
        self.edit("tests/judge.py", "    sys.exit(sj.main(CONFIG))", "    sj.main(CONFIG)")
        self.assertIn("PUBLIC_SCIENCE_JUDGE_ENTRY", self.run_validator()[0])
        self.edit("tests/judge.py", 'if __name__ == "__main__":\n    sj.main(CONFIG)', "sys.exit(sj.main(CONFIG))")
        self.assertIn("PUBLIC_SCIENCE_JUDGE_ENTRY", self.run_validator()[0])

    def test_from_import_entry_is_accepted(self) -> None:
        self.edit("tests/judge.py", "import science_judge as sj\n",
                  "import science_judge as sj\nfrom science_judge import main as run_main\n")
        self.edit("tests/judge.py", "    sys.exit(sj.main(CONFIG))", "    sys.exit(run_main(CONFIG))")
        self.assertNotIn("PUBLIC_SCIENCE_JUDGE_ENTRY", self.run_validator()[0])

    def test_empty_route_table_warns(self) -> None:
        text = (self.task / "tests/judge.py").read_text()
        start = text.index("    routes=(")
        end = text.index("    checkers=(")
        (self.task / "tests/judge.py").write_text(text[:start] + "    routes=(),\n" + text[end:])
        self.assertIn("PUBLIC_SCIENCE_NO_ROUTES", self.run_validator()[1])

    def test_timeout_arithmetic_is_folded(self) -> None:
        self.edit("tests/judge.py", "timeout_sec=60,", "timeout_sec=60 * 4,")
        self.assertNotIn("PUBLIC_SCIENCE_TIMEOUT_FORMULA", self.run_validator()[0])
        self.edit("tests/judge.py", "timeout_sec=60 * 4,", "timeout_sec=60 * 5,")
        self.assertIn("PUBLIC_SCIENCE_TIMEOUT_FORMULA", self.run_validator()[0])

    def test_non_constant_timeout_is_an_error(self) -> None:
        self.edit("tests/judge.py", "timeout_sec=60,", "timeout_sec=float('60'),")
        self.assertIn("PUBLIC_SCIENCE_TIMEOUT_FORMULA", self.run_validator()[0])

    def test_review_workers_are_bounded(self) -> None:
        for value in ("17", "0", '"some"', "WORKERS"):
            with self.subTest(value=value):
                self.edit("tests/judge.py", 'review_workers="all"', f"review_workers={value}")
                self.assertIn("PUBLIC_SCIENCE_DEFAULTS", self.run_validator()[0])
                self.edit("tests/judge.py", f"review_workers={value}", 'review_workers="all"')
        self.edit("tests/judge.py", 'review_workers="all"', "review_workers=16")
        self.edit("task.toml", "cpus = 2", "cpus = 1")
        errors, warnings, _ = self.run_validator()
        self.assertNotIn("PUBLIC_SCIENCE_DEFAULTS", errors)
        self.assertIn("PUBLIC_SCIENCE_DEFAULTS", warnings)

    def test_obsolete_backend_env_is_refused(self) -> None:
        for name in ("SCIENCE_REVIEW_BACKEND", "SCIENCE_REVIEW_WORKERS", "SCIENCE_CLI_SANDBOX", "SCIENCE_CONTEXT_BYTES"):
            with self.subTest(name=name):
                (self.task / "task.toml").write_text(TASK_TOML + f'\n[verifier.env]\n{name} = "${{{name}:-x}}"\n')
                self.assertIn("PUBLIC_SCIENCE_OBSOLETE_ENV", self.run_validator()[0])

    def test_model_credentials_stay_out_of_the_judge(self) -> None:
        for name in ("OPENAI_API_KEY", "ANTHROPIC_BASE_URL", "CODEX_HOME", "CLAUDE_CONFIG_DIR", "RSI_AGENT_HOME",
                     "MY_PROVIDER_API_KEY", "PROXY_BASE_URL"):
            with self.subTest(name=name):
                (self.task / "task.toml").write_text(TASK_TOML + f'\n[verifier.env]\n{name} = "${{{name}:-}}"\n')
                self.assertIn("PUBLIC_SCIENCE_MODEL_CREDENTIAL", self.run_validator()[0])
        (self.task / "task.toml").write_text(TASK_TOML + '\n[verifier.env]\nDATA_SEED = "${DATA_SEED:-7}"\n')
        errors = self.run_validator()[0]
        self.assertFalse(errors & {"PUBLIC_SCIENCE_MODEL_CREDENTIAL", "PUBLIC_SCIENCE_OBSOLETE_ENV"}, errors)

    def test_route_uids_must_not_overlap_the_agent_uids(self) -> None:
        self.edit("tests/judge.py", 'review_workers="all",', 'review_workers="all",\n    route_uid_base=60998,')
        self.assertIn("PUBLIC_SCIENCE_UID_OVERLAP", self.run_validator()[0])
        self.edit("tests/judge.py", "route_uid_base=60998,", "route_uid_base=60997,")
        self.assertNotIn("PUBLIC_SCIENCE_UID_OVERLAP", self.run_validator()[0])

    def test_deadlines_leave_room_for_rsi_agent(self) -> None:
        self.edit("tests/judge.py", "audit_seconds=300", "audit_seconds=11")
        self.assertIn("PUBLIC_SCIENCE_TIMEOUT_FORMULA", self.run_validator()[0])
        self.edit("tests/judge.py", "audit_seconds=11", "audit_seconds=12")
        self.assertNotIn("PUBLIC_SCIENCE_TIMEOUT_FORMULA", self.run_validator()[0])

    def test_judge_paths_and_v1_fields_are_refused(self) -> None:
        for extra in ('rsi_agent="/tmp/fake"', 'tests_dir="/srv"', 'logs_dir="/srv"', 'trajectory_dir="/srv"',
                      'tmp_dir="/srv"', "default_workers=2", "default_context_bytes=1000", 'model_schema_drop=("pattern",)'):
            with self.subTest(extra=extra):
                self.edit("tests/judge.py", 'review_workers="all",', f'review_workers="all",\n    {extra},')
                self.assertIn("PUBLIC_SCIENCE_JUDGE_ENTRY", self.run_validator()[0])
                self.edit("tests/judge.py", f'review_workers="all",\n    {extra},', 'review_workers="all",')

    def test_long_rule_text_warns(self) -> None:
        (self.task / "tests/reviewer.md").write_text("# Fixture reviewer\n" + "x" * (1 << 20))
        self.assertIn("PUBLIC_SCIENCE_PROMPT_SIZE", self.run_validator()[1])

    def test_thread_env_refuses_credentials(self) -> None:
        self.edit("tests/judge.py", 'thread_env=("OMP_NUM_THREADS",)', 'thread_env=("OMP_NUM_THREADS", "HTTPS_PROXY")')
        self.assertIn("PUBLIC_SCIENCE_THREAD_ENV", self.run_validator()[0])

    def test_placeholders_are_template_labels_only(self) -> None:
        rubrics = json.loads((self.task / "tests/rubrics.json").read_text())
        rubrics["target"] = "Fixture H = -J sum_<ij> s_i s_j with <s_i s_j> and <N>."
        (self.task / "tests/rubrics.json").write_text(json.dumps(rubrics))
        self.assertNotIn("PUBLIC_SCIENCE_PLACEHOLDER", self.run_validator()[1])
        rubrics["target"] = "Fixture <one-sentence scientific objective>"
        (self.task / "tests/rubrics.json").write_text(json.dumps(rubrics))
        self.assertIn("PUBLIC_SCIENCE_PLACEHOLDER", self.run_validator()[1])

    def test_schema_keywords_are_the_supported_subset(self) -> None:
        schema = review_schema(IDS)
        schema["properties"]["results"]["items"]["oneOf"] = [{"required": ["id"]}]
        (self.task / "tests/review.schema.json").write_text(json.dumps(schema))
        self.assertIn("PUBLIC_SCIENCE_SCHEMA_KEYWORD", self.run_validator()[0])

    def test_own_judge_without_the_library_is_flagged(self) -> None:
        (self.task / "tests/science_judge.py").unlink()
        (self.task / "tests/judge.py").write_text("print('own judge')\nopen('/logs/verifier/reward.json', 'x').write('{}')\n")
        errors, warnings, _ = self.run_validator()
        self.assertIn("PUBLIC_SCIENCE_JUDGE_LIBRARY_UNUSED", warnings)
        self.assertNotIn("PUBLIC_SCIENCE_JUDGE_LIBRARY", errors)
        self.assertIn("PUBLIC_SCIENCE_RSI_AGENT_MISSING", errors)

    def test_own_judge_calling_rsi_agent_is_accepted(self) -> None:
        (self.task / "tests/science_judge.py").unlink()
        calls = {
            "python argv": (
                "judge.py",
                "import subprocess\nsubprocess.run(['/usr/local/bin/rsi-agent', 'exec', '--prompt-file', 'p.md', "
                "'--output', 'o.json'], check=False)\nprint('own judge')\nopen('/logs/verifier/reward.json', 'x').write('{}')\n",
            ),
            "shell": (
                "review.sh",
                "#!/bin/bash\nrsi-agent exec --prompt-file /tmp/p.md --output /tmp/o.json --timeout 60\n",
            ),
        }
        for label, (name, text) in calls.items():
            with self.subTest(label):
                (self.task / "tests/judge.py").write_text("print('own judge')\nopen('/logs/verifier/reward.json', 'x').write('{}')\n")
                (self.task / "tests" / name).write_text(text)
                errors, _, validator = self.run_validator()
                self.assertNotIn("PUBLIC_SCIENCE_RSI_AGENT_MISSING", errors)
                self.assertEqual(validator.public_science_report["rsi_agent_calls"], [f"tests/{name}"])
                (self.task / "tests" / name).unlink(missing_ok=name != "judge.py")

    def test_review_schema_count_must_equal_n(self) -> None:
        schema = review_schema(IDS)
        schema["properties"]["results"]["maxItems"] = 3
        (self.task / "tests/review.schema.json").write_text(json.dumps(schema))
        self.assertIn("PUBLIC_SCIENCE_REVIEW_SCHEMA", self.run_validator()[0])

    def test_review_schema_enum_must_equal_ids(self) -> None:
        (self.task / "tests/review.schema.json").write_text(json.dumps(review_schema(["R01", "R03"])))
        self.assertIn("PUBLIC_SCIENCE_REVIEW_SCHEMA", self.run_validator()[0])

    @unittest.skipUnless(HAVE_YAML, "PyYAML is needed for contract checks")
    def test_completion_must_name_every_rubric(self) -> None:
        self.edit("tests/science-contract.yaml", "all_of: [R01, R02]", "all_of: [R01]")
        self.assertIn("PUBLIC_SCIENCE_ID_CLOSURE", self.run_validator()[0])

    def test_judge_fields_are_required(self) -> None:
        self.edit("task.toml", 'visibility = "public"', 'visibility = "invalid"')
        self.assertIn("PUBLIC_SCIENCE_JUDGE_FIELDS", self.run_validator()[0])

    def test_model_access_is_required(self) -> None:
        self.edit("task.toml", "model_access = true", "model_access = false")
        self.assertIn("PUBLIC_SCIENCE_JUDGE_FIELDS", self.run_validator()[0])

    def test_clean_image_cannot_mislead_on_a_public_judge(self) -> None:
        # A public Judge always starts from the clean Work image; RSI-Harness
        # ignores clean_image there, so false is refused and true is redundant.
        for line, severity in (
            ("clean_image = false", "ERROR"),
            ('clean_image = "false"', "ERROR"),
            ("clean_image = true", "WARNING"),
        ):
            with self.subTest(line=line):
                original = (self.task / "task.toml").read_text()
                self.edit("task.toml", "model_access = true", f"model_access = true\n{line}")
                errors, warnings, _ = self.run_validator()
                expected, other = (errors, warnings) if severity == "ERROR" else (warnings, errors)
                self.assertIn("PUBLIC_SCIENCE_CLEAN_IMAGE", expected)
                self.assertNotIn("PUBLIC_SCIENCE_CLEAN_IMAGE", other)
                # Known to the profile, so never "unknown RSI-Harness verifier metadata".
                self.assertNotIn("JUDGE_METADATA_INVALID", errors)
                if severity == "WARNING":
                    self.assertEqual(errors, set())
                (self.task / "task.toml").write_text(original)
        errors, warnings, _ = self.run_validator()
        self.assertNotIn("PUBLIC_SCIENCE_CLEAN_IMAGE", errors | warnings)

    def test_judge_model_is_required_by_llm_reviews(self) -> None:
        # Version 5 reviews each rubric with rsi-agent llm, which needs judge_model.
        errors, warnings, _ = self.run_validator()
        self.assertNotIn("PUBLIC_SCIENCE_JUDGE_MODEL", errors | warnings)
        original = (self.task / "task.toml").read_text()
        model = 'judge_model = "gpt-6-sol"'
        for new, refused in (
            ("", True),
            ('judge_model = " "', True),
            ("judge_model = 5", True),
            ('judge_model = "gpt 6"', True),
            ('judge_model = "gpt-6\\u0007"', True),
            (f'{model}\njudge_model_effort = "huge"', True),
            ('judge_model_effort = "high"', True),
            (f'{model}\njudge_model_effort = "high"', False),
            ('judge_model = "another-model"', False),
            ('judge_model = "gpt-6-astra"', False),
            ('judge_model = "gpt-6-astra"\njudge_model_effort = "medium"', False),
        ):
            with self.subTest(new=new):
                self.edit("task.toml", model, new)
                errors, warnings, _ = self.run_validator()
                if refused:
                    self.assertIn("PUBLIC_SCIENCE_JUDGE_MODEL", errors)
                else:
                    self.assertEqual(errors, set())
                    self.assertNotIn("PUBLIC_SCIENCE_JUDGE_MODEL", warnings)
                self.assertNotIn("JUDGE_METADATA_INVALID", errors)
                (self.task / "task.toml").write_text(original)

    def test_judge_model_is_unused_by_an_exec_release(self) -> None:
        with self.older_release(judge_without_root="landlock"):
            errors, warnings, _ = self.run_validator()
        self.assertEqual(errors, {"SCIENCE_TRACK_LIBRARY"})
        self.assertIn("PUBLIC_SCIENCE_JUDGE_MODEL", warnings)

    def test_review_evidence_chars_is_bounded(self) -> None:
        for value, refused in (("0", True), ("600_001", True), ("1 << 20", True), ("200_000", False), ("600_000", False)):
            with self.subTest(value=value):
                self.edit("tests/judge.py", 'review_workers="all",', f'review_workers="all",\n    review_evidence_chars={value},')
                errors = self.run_validator()[0]
                self.assertEqual("PUBLIC_SCIENCE_DEFAULTS" in errors, refused, errors)
                self.edit("tests/judge.py", f'review_workers="all",\n    review_evidence_chars={value},', 'review_workers="all",')

    def test_task_submission_budget_is_known_and_cannot_be_one(self) -> None:
        original = (self.task / "task.toml").read_text()
        for value, valid in (("3", True), ("1", False), ("0", False), ("true", False), ('"3"', False)):
            with self.subTest(value=value):
                self.edit("task.toml", "model_access = true", f"model_access = true\nmax_submissions = {value}")
                errors = self.run_validator()[0]
                self.assertNotIn("JUDGE_METADATA_INVALID", errors)
                self.assertEqual("JUDGE_MAX_SUBMISSIONS_INVALID" in errors, not valid, errors)
                (self.task / "task.toml").write_text(original)

    def test_unknown_judge_metadata_is_still_refused(self) -> None:
        self.edit("task.toml", "model_access = true", "model_access = true\nclean_images = true")
        self.assertIn("JUDGE_METADATA_INVALID", self.run_validator()[0])

    def test_workdir_must_not_be_root(self) -> None:
        self.edit("task.toml", 'workdir = "/workspace"', 'workdir = "/"')
        self.assertIn("PUBLIC_SCIENCE_WORKDIR", self.run_validator()[0])

    def test_workdir_must_not_overlap_harness_mounts(self) -> None:
        self.edit("task.toml", 'workdir = "/workspace"', 'workdir = "/logs"')
        self.assertIn("PUBLIC_SCIENCE_WORKDIR", self.run_validator()[0])

    def older_release(self, *, accepted: bool = True, judge_without_root: str = "refused") -> mock._patch:
        """Make tests/science_judge.py a copy of a synthetic older release, listed in a temporary table."""
        path = self.task / "tests/science_judge.py"
        path.write_bytes(path.read_bytes() + b"# an older release\n")
        table = json.loads(RELEASES.read_text())
        entry = {"version": "0", "sha256": hashlib.sha256(path.read_bytes()).hexdigest(), "accepted": accepted,
                 "judge_without_root": judge_without_root, "summary": "Fixture release."}
        if not accepted:
            entry["reason"] = "fixture withdrawal"
        table["releases"].insert(0, entry)
        releases = self.tmp / "releases.json"
        releases.write_text(json.dumps(table))
        checker = VALIDATOR.public_science_checker()
        checker.JUDGE_RELEASES = releases
        return mock.patch.object(VALIDATOR, "public_science_checker", lambda: checker)

    def test_releases_table_lists_the_current_library(self) -> None:
        checker = VALIDATOR.public_science_checker()
        current, releases = checker.judge_releases()
        release = releases[hashlib.sha256(LIBRARY.read_bytes()).hexdigest()]
        self.assertEqual((release.version, release.accepted, current), (current, True, release.version))
        library = load(LIBRARY, "science_judge_for_releases")
        self.assertEqual(library.__version__, current)
        # Released versions stay valid: version 3 (the copy every task authored before version 4 carries).
        self.assertEqual(
            {r.version: r.sha256 for r in releases.values()}["3"],
            "48850c287f88bbe75ee104d6141e724d23b1999f290f37128a331bbba5dcd359",
        )
        self.assertEqual({r.version for r in releases.values() if not r.accepted}, {"8.1"})
        # 9.3 keeps its identity after 9.4; 9.4 adds the userns mode.
        self.assertEqual(
            {r.version: r.sha256 for r in releases.values()}["9.3"],
            "ceb4827c882a60859b9f415ef674d5315938ff01bbce4805443e92eba9877104",
        )
        self.assertEqual({r.version: r.judge_without_root for r in releases.values()}["9.4"], "userns")
        # Version 5 reviews with rsi-agent llm; 3 and 4 review with rsi-agent exec.
        self.assertEqual({r.version: r.reviews for r in releases.values()}, {"3": "exec", "4": "exec", "5": "llm", "6": "llm", "7": "llm", "8": "llm", "8.1": "llm", "8.2": "llm", "9": "llm", "9.1": "llm", "9.2": "llm", "9.3": "llm", "9.4": "llm", "10": "llm", "11": "llm", "12": "llm", "13": "llm"})

    def test_an_older_release_requires_track_migration(self) -> None:
        with self.older_release():
            errors, warnings, validator = self.run_validator()
        self.assertIn("SCIENCE_TRACK_LIBRARY", errors)
        self.assertIn("PUBLIC_SCIENCE_JUDGE_LIBRARY_RELEASE", warnings)
        self.assertEqual(validator.public_science_report["judge_library"]["version"], "0")
        self.assertEqual(validator.public_science_report["judge_library"]["checked_against"], "tests/science_judge.py")

    def test_a_release_no_longer_accepted_is_refused(self) -> None:
        with self.older_release(accepted=False):
            errors, _warnings, validator = self.run_validator()
        self.assertIn("PUBLIC_SCIENCE_JUDGE_LIBRARY", errors)
        message = [f.message for f in validator.findings if f.code == "PUBLIC_SCIENCE_JUDGE_LIBRARY"][0]
        self.assertIn("no longer accepted: fixture withdrawal", message)

    def test_the_judge_must_run_as_root_with_a_release_that_needs_it(self) -> None:
        self.edit("task.toml", 'environment_mode = "shared"', 'environment_mode = "shared"\nuser = "nobody"')
        with self.older_release(judge_without_root="refused"):
            self.assertIn("PUBLIC_SCIENCE_JUDGE_USER", self.run_validator()[0])

    def test_a_judge_without_root_is_a_warning_with_landlock(self) -> None:
        self.edit("task.toml", 'environment_mode = "shared"', 'environment_mode = "shared"\nuser = "nobody"')
        errors, warnings, validator = self.run_validator()
        self.assertNotIn("PUBLIC_SCIENCE_JUDGE_USER", errors)
        self.assertIn("PUBLIC_SCIENCE_JUDGE_USER", warnings)
        message = [f.message for f in validator.findings if f.code == "PUBLIC_SCIENCE_JUDGE_USER"][0]
        self.assertIn("or else in its own user namespaces", message)
        with self.older_release(judge_without_root="landlock"):
            errors, warnings, validator = self.run_validator()
        self.assertIn("PUBLIC_SCIENCE_JUDGE_USER", warnings)
        message = [f.message for f in validator.findings if f.code == "PUBLIC_SCIENCE_JUDGE_USER"][0]
        self.assertIn("where the kernel has no Landlock", message)

    def test_only_the_operator_sets_the_isolation_fallback(self) -> None:
        for relative, old, new in (
            ("task.toml", 'environment_mode = "shared"',
             'environment_mode = "shared"\n\n[verifier.env]\nRSI_JUDGE_ISOLATION_FALLBACK = "same-user"'),
            ("environment/Dockerfile", "WORKDIR /workspace\n", "WORKDIR /workspace\nENV RSI_JUDGE_ISOLATION_FALLBACK=same-user\n"),
            ("tests/test.sh", "exec python3", "export RSI_JUDGE_ISOLATION_FALLBACK=same-user\nexec python3"),
            # private would lift the AF_UNIX rule in a shared network namespace.
            ("environment/Dockerfile", "WORKDIR /workspace\n", "WORKDIR /workspace\nENV RSI_JUDGE_NETNS=private\n"),
            ("tests/test.sh", "exec python3", "export RSI_JUDGE_ALLOW_MISSING_LANDLOCK_SIGNAL=1\nexec python3"),
        ):
            with self.subTest(relative=relative):
                original = (self.task / relative).read_text()
                self.edit(relative, old, new)
                self.assertIn("PUBLIC_SCIENCE_ISOLATION_OVERRIDE", self.run_validator()[0])
                (self.task / relative).write_text(original)
        # The library itself names the variable; its copy is not a finding.
        self.assertNotIn("PUBLIC_SCIENCE_ISOLATION_OVERRIDE", self.run_validator()[0])

    def test_a_root_verifier_user_is_accepted(self) -> None:
        self.edit("task.toml", 'environment_mode = "shared"', 'environment_mode = "shared"\nuser = "root"')
        self.assertNotIn("PUBLIC_SCIENCE_JUDGE_USER", self.run_validator()[0])

    def test_a_non_root_image_user_reaches_the_judge(self) -> None:
        self.edit("environment/Dockerfile", "WORKDIR /workspace\n", "WORKDIR /workspace\nUSER 1000\n")
        self.assertIn("PUBLIC_SCIENCE_JUDGE_USER", self.run_validator()[1])
        with self.older_release(judge_without_root="refused"):
            self.assertIn("PUBLIC_SCIENCE_JUDGE_USER", self.run_validator()[0])

    def test_an_earlier_stage_user_is_ignored(self) -> None:
        self.edit("environment/Dockerfile", "FROM python:3.12-slim\n", "FROM python:3.12-slim AS build\nUSER 1000\nFROM python:3.12-slim\n")
        errors, warnings, _ = self.run_validator()
        self.assertNotIn("PUBLIC_SCIENCE_JUDGE_USER", errors | warnings)

    def test_the_image_should_seed_the_candidate(self) -> None:
        self.edit("environment/Dockerfile", "COPY starter/ /workspace/candidate/\n", "")
        errors, warnings, _ = self.run_validator()
        self.assertNotIn("PUBLIC_SCIENCE_CANDIDATE_SEED", errors)
        self.assertIn("PUBLIC_SCIENCE_CANDIDATE_SEED", warnings)

    def test_public_copy_is_legacy_layout(self) -> None:
        (self.task / "environment/public").mkdir()
        (self.task / "environment/public/rubrics.json").write_text("{}")
        self.assertIn("PUBLIC_SCIENCE_LEGACY_LAYOUT", self.run_validator()[0])

    def test_root_rule_file_is_legacy_layout(self) -> None:
        for name in ("rubrics.json", "sources.json"):
            shutil.copy(self.task / "tests" / name, self.task / name)
            self.assertIn("PUBLIC_SCIENCE_LEGACY_LAYOUT", self.run_validator()[0], name)
            (self.task / name).unlink()

    def test_duplicate_json_key_is_rejected(self) -> None:
        (self.task / "tests/rubrics.json").write_text('{"task_id": "a", "task_id": "b"}')
        self.assertIn("PUBLIC_SCIENCE_JSON_INVALID", self.run_validator()[0])

    def test_entry_must_exec_a_tests_file(self) -> None:
        self.edit("tests/test.sh", "/tests/judge.py", "/tests/missing.py")
        self.assertIn("PUBLIC_SCIENCE_TEST_ENTRY", self.run_validator()[0])

    def test_source_contract_must_match_bytes(self) -> None:
        source = self.tmp / "source.yaml"
        source.write_text(CONTRACT + "# changed\n")
        self.assertIn("PUBLIC_SCIENCE_SOURCE_CONTRACT_MISMATCH", self.run_validator(source_contract=source)[0])
        source.write_text(CONTRACT)
        self.assertNotIn("PUBLIC_SCIENCE_SOURCE_CONTRACT_MISMATCH", self.run_validator(source_contract=source)[0])

    def write_sources(self, data: object) -> None:
        (self.task / "tests/sources.json").write_text(json.dumps(data))

    def sources_findings(self, data: object) -> tuple[set[str], set[str]]:
        self.write_sources(data)
        errors, warnings, _ = self.run_validator()
        prefix = ("PUBLIC_SCIENCE_SOURCES_", "PUBLIC_SCIENCE_JSON_INVALID")
        return {c for c in errors if c.startswith(prefix)}, {c for c in warnings if c.startswith(prefix)}

    def test_template_sources_block_matches_the_validator(self) -> None:
        checker = load(CHECKER, "public_science_checker_sources")
        block = json.loads(template_block("## `tests/sources.json`", "json"))
        self.assertEqual(set(block), {"sources"})
        (entry,) = block["sources"]
        self.assertEqual(set(entry), checker.SOURCE_KEYS)
        self.assertEqual(set(entry["source"]), set(checker.CITATION_KEYS))
        for value, allowed in ((entry["kind"], checker.SOURCE_KINDS), (entry["status"], checker.SOURCE_STATUSES)):
            self.assertEqual(value.strip("<>").split(" | "), list(allowed))

    def test_sources_file_is_required_and_strict_json(self) -> None:
        (self.task / "tests/sources.json").unlink()
        self.assertIn("PUBLIC_SCIENCE_SOURCES_MISSING", self.run_validator()[0])
        (self.task / "tests/sources.json").write_text('{"sources": [], "sources": []}')
        self.assertIn("PUBLIC_SCIENCE_JSON_INVALID", self.run_validator()[0])

    def test_sources_shape(self) -> None:
        self.assertEqual(self.sources_findings([SOURCE])[0], {"PUBLIC_SCIENCE_SOURCES_SHAPE"})
        for change in ({"kind": "table"}, {"status": "checked"}, {"extra": "x"}, {"check": ""}):
            self.assertEqual(self.sources_findings({"sources": [{**SOURCE, **change}]})[0],
                             {"PUBLIC_SCIENCE_SOURCES_SHAPE"}, change)
        without_check = {k: v for k, v in SOURCE.items() if k != "check"}
        self.assertIn("PUBLIC_SCIENCE_SOURCES_SHAPE", self.sources_findings({"sources": [without_check]})[0])
        self.assertIn("PUBLIC_SCIENCE_SOURCES_SHAPE", self.sources_findings({"sources": [SOURCE, SOURCE]})[0])
        derived = {**SOURCE, "kind": "unit", "derivation": "t = t_LJ * sqrt(48) (fixture)."}
        self.assertEqual(self.sources_findings({"sources": [derived]}), (set(), set()))

    def test_every_source_cites_url_version_and_locator(self) -> None:
        for key in ("url", "version", "locator"):
            source = {k: v for k, v in SOURCE["source"].items() if k != key}
            self.assertEqual(self.sources_findings({"sources": [{**SOURCE, "source": source}]})[0],
                             {"PUBLIC_SCIENCE_SOURCES_CITATION"}, key)
        local = {**SOURCE["source"], "url": "fixture.pdf"}
        self.assertEqual(self.sources_findings({"sources": [{**SOURCE, "source": local}]})[0],
                         {"PUBLIC_SCIENCE_SOURCES_CITATION"})
        for version in ("main", "refs/heads/main", "origin/master", "latest/"):
            moving = {**SOURCE["source"], "version": version}
            self.assertEqual(self.sources_findings({"sources": [{**SOURCE, "source": moving}]}),
                             (set(), {"PUBLIC_SCIENCE_SOURCES_VERSION"}), version)

    def test_empty_sources_need_a_reason(self) -> None:
        self.assertEqual(self.sources_findings({"sources": []})[0], {"PUBLIC_SCIENCE_SOURCES_EMPTY"})
        self.assertEqual(self.sources_findings({"sources": [], "no_external_sources": " "})[0],
                         {"PUBLIC_SCIENCE_SOURCES_EMPTY"})
        self.assertEqual(self.sources_findings({"sources": [], "no_external_sources": "Fixture reason."})[0], set())
        self.assertEqual(self.sources_findings({"sources": [SOURCE], "no_external_sources": "Fixture."})[0],
                         {"PUBLIC_SCIENCE_SOURCES_EMPTY"})

    @unittest.skipUnless(HAVE_YAML, "PyYAML is needed for contract checks")
    def test_unresolved_sources_are_launch_blockers(self) -> None:
        unresolved = {"sources": [{**SOURCE, "status": "unresolved"}]}
        self.assertEqual(self.sources_findings(unresolved)[0], {"PUBLIC_SCIENCE_SOURCES_UNRESOLVED"})
        self.edit("tests/science-contract.yaml", "launch_blockers: []", "launch_blockers: ['sources.json S010: open']")
        self.assertEqual(self.sources_findings(unresolved)[0], {"PUBLIC_SCIENCE_SOURCES_UNRESOLVED"})
        self.edit("tests/science-contract.yaml", "S010", "S01")
        errors, _, validator = self.run_validator()
        self.assertNotIn("PUBLIC_SCIENCE_SOURCES_UNRESOLVED", errors)
        self.assertEqual(validator.public_science_report["sources"], {"entries": 1, "unresolved": 1})

    def test_data_file_sources_match_the_manifest(self) -> None:
        data_file = {"sources": [{**SOURCE, "kind": "data_file", "used": "ratings.csv"}]}
        self.assertEqual(self.sources_findings(data_file)[0], {"PUBLIC_SCIENCE_SOURCES_DATA_FILE"})
        data = self.task / "environment/data"
        data.mkdir()
        manifest = {"upstream_repository": "https://example.org/repo", "commit": "0" * 40,
                    "acquired_utc": "2026-01-01T00:00:00Z",
                    "files": [{"path": "other.csv", "source": "https://example.org/other.csv", "bytes": 1,
                               "sha256": "0" * 64}]}
        (data / "manifest.json").write_text(json.dumps(manifest))
        self.assertEqual(self.sources_findings(data_file)[0], {"PUBLIC_SCIENCE_SOURCES_DATA_FILE"})
        manifest["files"][0]["path"] = "ratings.csv"
        (data / "manifest.json").write_text(json.dumps(manifest))
        self.assertEqual(self.sources_findings(data_file)[0], set())
        for used in (["ratings.csv"], {"a": 1}):
            self.assertEqual(self.sources_findings({"sources": [{**SOURCE, "kind": "data_file", "used": used}]})[0],
                             {"PUBLIC_SCIENCE_SOURCES_SHAPE"})

    def test_retired_track_name_is_rejected(self) -> None:
        self.edit("tests/science-contract.yaml", "science_track: scientific_discovery", "science_track: artifact")
        errors, _, _ = self.run_validator()
        self.assertIn("SCIENCE_TRACK_REQUIRED", errors)

    def test_adapter_cannot_fall_through_to_public_profile(self) -> None:
        (self.task / "science-adapter.json").write_text("{}")
        _, _, validator = self.run_validator()
        self.assertIsNone(validator.public_science_report)
        self.assertIsNone(validator.science_report)
        self.assertIsNone(validator.profile)
        self.assertIn("SCIENCE_PROFILE_UNSUPPORTED", {f.code for f in validator.findings})


@unittest.skipUnless(HAVE_YAML, "PyYAML required")
class HiddenScienceValidatorTest(unittest.TestCase):
    setUp = PublicScienceValidatorTest.setUp
    tearDown = PublicScienceValidatorTest.tearDown
    run_validator = PublicScienceValidatorTest.run_validator
    edit = PublicScienceValidatorTest.edit

    def test_malformed_verification_is_reported_without_crashing(self):
        import yaml
        contract = self.task / "tests/science-contract.yaml"
        value = yaml.safe_load(contract.read_text())
        value["verification_contract"] = []
        contract.write_text(yaml.safe_dump(value))
        errors, _, _ = self.run_validator()
        self.assertTrue(errors)

    def hidden(self):
        import yaml
        self.edit("task.toml", 'visibility = "public"', 'visibility = "hidden"\nclean_image = true')
        self.edit("tests/judge.py", 'science_track="scientific_discovery"', 'science_track="benchmark"')
        contract = self.task / "tests/science-contract.yaml"
        value = yaml.safe_load(contract.read_text())
        value["science_track"] = "benchmark"
        value["verification_contract"]["visibility"] = {
            "specification": "hidden", "verifier_code": "hidden", "test_instances": "full",
            "reference_answers_and_evidence": "full", "feedback": "limited"}
        contract.write_text(yaml.safe_dump(value))
        (self.task / "instruction.md").write_text("Solve the fixture problem. Submit candidate with rsi-submit for feedback.")
        shutil.copyfile(self.task / "instruction.md", self.task / "tests/feedback-context.md")
        return self.task / "environment/science-public"

    def test_hidden_mode_validates_and_preserves_model_review(self):
        self.hidden()
        errors, warnings, validator = self.run_validator()
        self.assertFalse(errors, errors)
        self.assertNotIn("INSTRUCTION_SCIENCE_REFERENCE_MISSING", warnings)
        self.assertEqual(validator.public_science_report["science_track"], "benchmark")

    def test_current_solved_benchmark_is_rejected_with_either_network_mode(self):
        import yaml
        self.hidden()
        path = self.task / "tests/science-contract.yaml"
        value = yaml.safe_load(path.read_text())
        value["schema_version"] = "rsi-science-contract/0.8-draft"
        value["target"]["problem_status"] = "solved"
        value["verification_contract"]["result_scope"] = "direct"
        value["verification_contract"]["visibility"].update(
            test_instances="hidden", reference_answers_and_evidence="hidden")
        path.write_text(yaml.safe_dump(value))
        self.assertIn("SCIENCE_STUDY_PROFILE", self.run_validator()[0])
        self.edit("task.toml", 'network_mode = "public"', 'network_mode = "no-network"')
        self.assertIn("SCIENCE_STUDY_PROFILE", self.run_validator()[0])
        value["target"]["problem_status"] = "open"
        path.write_text(yaml.safe_dump(value))
        errors, _, validator = self.run_validator()
        self.assertFalse(errors, errors)
        self.assertEqual(validator.public_science_report["score_direction"], "maximize")

    def test_current_objectives_preserve_visibility_and_llm_scoring(self):
        import yaml
        path = self.task / "tests/science-contract.yaml"
        for track in ("scientific_discovery", "benchmark"):
            if track == "benchmark":
                self.hidden()
            for objective in ("claim", "optimization", "mixed"):
                with self.subTest(track=track, objective=objective):
                    value = yaml.safe_load(path.read_text())
                    value["schema_version"] = "rsi-science-contract/0.8-draft"
                    value["target"].update(problem_status="open", objective_type=objective)
                    value["verification_contract"]["result_scope"] = "direct"
                    if track == "benchmark":
                        value["verification_contract"]["visibility"].update(
                            test_instances="hidden", reference_answers_and_evidence="hidden")
                    path.write_text(yaml.safe_dump(value))
                    errors, _, validator = self.run_validator()
                    self.assertFalse(errors, errors)
                    self.assertEqual(validator.public_science_report["science_track"], track)
                    self.assertEqual(validator.public_science_report["score_direction"], "maximize")
        value["target"].update(objective_type="optimization", claims=[])
        for requirement in value["verification_contract"]["requirements"]:
            requirement["claim_supported"] = []
        path.write_text(yaml.safe_dump(value))
        self.assertFalse(self.run_validator()[0])
        for invalid in (None, "prediction", "", 3):
            value["target"]["objective_type"] = invalid
            path.write_text(yaml.safe_dump(value))
            self.assertIn("SCIENCE_STUDY_PROFILE", self.run_validator()[0])

    def test_feedback_context_must_match_public_instruction(self):
        self.hidden()
        (self.task / "tests/feedback-context.md").write_text("hidden criterion")
        self.assertIn("SCIENCE_FEEDBACK_CONTEXT", self.run_validator()[0])

    def test_open_benchmark_accepts_public_or_explicit_offline_network(self):
        import yaml
        self.hidden()
        path = self.task / "tests/science-contract.yaml"
        value = yaml.safe_load(path.read_text())
        value["schema_version"] = "rsi-science-contract/0.8-draft"
        value["target"]["problem_status"] = "open"
        value["verification_contract"]["result_scope"] = "direct"
        value["verification_contract"]["visibility"].update(
            test_instances="hidden", reference_answers_and_evidence="hidden")
        path.write_text(yaml.safe_dump(value))
        task_toml = self.task / "task.toml"
        original = task_toml.read_text()
        for mode in ("no-network", "public"):
            with self.subTest(network_mode=mode):
                task_toml.write_text(original.replace('network_mode = "public"',
                                                      f'network_mode = "{mode}"'))
                errors, _, _ = self.run_validator()
                self.assertFalse(errors, errors)
        value["target"]["problem_status"] = "solved"
        path.write_text(yaml.safe_dump(value))
        self.assertIn("SCIENCE_STUDY_PROFILE", self.run_validator()[0])

    def test_private_export_rejected(self):
        public = self.hidden()
        public.mkdir()
        shutil.copyfile(self.task / "tests/rubrics.json", public / "rubrics.json")
        self.assertIn("SCIENCE_PUBLIC_STANDARD_LAYOUT", self.run_validator()[0])

    def test_missing_track_rejected(self):
        self.hidden()
        self.edit("tests/science-contract.yaml", "science_track: benchmark\n", "")
        self.assertIn("SCIENCE_TRACK_REQUIRED", self.run_validator()[0])

    def test_wrong_config_track_rejected(self):
        self.hidden()
        self.edit("tests/judge.py", 'science_track="benchmark"', 'science_track="scientific_discovery"')
        self.assertIn("SCIENCE_TRACK_CONFIG", self.run_validator()[0])

    def test_work_snapshot_and_wrong_contract_rejected(self):
        self.hidden()
        self.edit("task.toml", "clean_image = true", "clean_image = false")
        self.edit("tests/science-contract.yaml", "verifier_code: hidden", "verifier_code: full")
        errors, _, _ = self.run_validator()
        self.assertIn("SCIENCE_HIDDEN_CLEAN_IMAGE", errors)
        self.assertIn("SCIENCE_VISIBILITY_CONTRACT", errors)

    def test_hidden_instruction_may_describe_private_or_candidate_test_paths(self):
        self.hidden()
        instruction = self.task / "instruction.md"
        original = instruction.read_text()
        for explanation in (
            "The private /tests/reviewer.md is not available. Do not read it.",
            "Write your own checks under /workspace/candidate/tests/test_probe.py.",
        ):
            with self.subTest(explanation=explanation):
                instruction.write_text(original + "\n" + explanation + "\n")
                shutil.copyfile(instruction, self.task / "tests/feedback-context.md")
                self.assertFalse(self.run_validator()[0])

    def test_default_instruction_template_passes_reference_validation(self):
        self.hidden()
        instruction = template_block("## `instruction.md`", "markdown")
        instruction = instruction.replace("<WORKDIR>", "/workspace")
        instruction = re.sub(r"<[^>]+>", "Fixture", instruction)
        (self.task / "instruction.md").write_text(instruction)
        shutil.copyfile(self.task / "instruction.md", self.task / "tests/feedback-context.md")
        errors, warnings, _ = self.run_validator()
        self.assertFalse(errors, errors)
        self.assertNotIn("INSTRUCTION_SCIENCE_REFERENCE_MISSING", warnings)

    def test_missing_submit_instruction_warns(self):
        self.hidden()
        self.edit("instruction.md", "rsi-submit", "submit")
        self.assertIn("INSTRUCTION_SCIENCE_REFERENCE_MISSING", self.run_validator()[1])

    def test_omitted_visibility_uses_harness_hidden_default(self):
        self.hidden()
        self.edit("task.toml", 'visibility = "hidden"\n', '')
        self.assertFalse(self.run_validator()[0])


class DirectModelCallScanTest(unittest.TestCase):
    """tests/ code reaches a model only through rsi-agent; rule text may name anything."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="public-science-scan-"))
        self.task = write_package(self.tmp)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp)

    def codes(self) -> tuple[set[str], set[str]]:
        findings = VALIDATOR.Validator(self.task).validate()
        return ({f.code for f in findings if f.severity == "ERROR"}, {f.code for f in findings if f.severity == "WARNING"})

    def test_positives(self) -> None:
        cases = {
            "import openai": ("helper.py", "import openai\n"),
            "from anthropic import": ("helper.py", "from anthropic import Anthropic\n"),
            "from google import genai": ("helper.py", "from google import genai\n"),
            "import requests": ("helper.py", "import requests\n"),
            "from urllib import request": ("helper.py", "from urllib import request\n"),
            "dynamic import of a model sdk": ("helper.py", "import importlib\nimportlib.import_module('litellm')\n"),
            "codex argv": ("helper.py", "import subprocess\nsubprocess.run(['codex', 'exec', '-'], check=False)\n"),
            "codex path argv": ("helper.py", "import subprocess\nsubprocess.Popen(('/usr/local/bin/codex', 'exec'))\n"),
            "shell string": ("helper.py", "import os\nos.system('claude -p hello')\n"),
            "which": ("helper.py", "import shutil\nshutil.which('gemini')\n"),
            "claude in test.sh": ("test.sh", "#!/bin/bash\nset -euo pipefail\nclaude -p review\nexec python3 -I -B /tests/judge.py\n"),
            "chat completions url": ("helper.py", "from urllib.request import urlopen\nurlopen('http://127.0.0.1:9/v1/chat/completions')\n"),
            "api key": ("helper.py", "import os\nkey = os.environ['OPENAI_API_KEY']\n"),
            "agent home": ("helper.sh", "#!/bin/sh\nls \"$RSI_AGENT_HOME\"\n"),
            "curl to responses": ("fetch.sh", "#!/bin/sh\ncurl -s https://proxy.internal/v1/responses -d @body.json\n"),
            "provider host": ("helper.py", "HOST = 'api.anthropic.com'\n"),
            "env argv": ("helper.py", "import subprocess\nsubprocess.run(['env', 'A=1', 'codex', 'exec', '-'])\n"),
            "bash -c argv": ("helper.py", "import subprocess\nsubprocess.run(['bash', '-c', 'codex exec -'])\n"),
            "shell=True env": ("helper.py", "import subprocess\nsubprocess.run('env claude -p hi', shell=True)\n"),
            "args= keyword": ("helper.py", "import subprocess\nsubprocess.run(args=('timeout', '30', 'gemini', 'x'))\n"),
            "os.execvp": ("helper.py", "import os\nos.execvp('/usr/bin/env', ['env', 'codex', 'exec'])\n"),
            "python -c in python": ("helper.py", "import subprocess\nsubprocess.run(['python3', '-c', 'import openai'])\n"),
            "bash -c in shell": ("helper.sh", "#!/bin/sh\nbash -c 'claude -p hi'\n"),
            "bash -ec in shell": ("helper.sh", "#!/bin/sh\nbash -e -o pipefail -c 'set -x; claude -p hi'\n"),
            "sudo": ("helper.sh", "#!/bin/sh\nsudo -u nobody codex exec hi\n"),
            "su -c": ("helper.sh", "#!/bin/sh\nsu nobody -s /bin/sh -c 'gemini -p hi'\n"),
            "npx scoped": ("helper.sh", "#!/bin/sh\nnpx @openai/codex exec hi\n"),
            "npx claude-code": ("helper.sh", "#!/bin/sh\nnpx -y @anthropic-ai/claude-code@1.0 -p hi\n"),
            "uvx aider": ("helper.sh", "#!/bin/sh\nuvx aider-chat --message hi\n"),
            "nohup timeout": ("helper.sh", "#!/bin/sh\nnohup timeout -s KILL 30 opencode run hi &\n"),
            "env -S": ("helper.sh", "#!/bin/sh\nenv -S 'qwen -p hi'\n"),
            "python3 -c in shell": ("helper.sh", "#!/bin/sh\npython3 -c 'import openai'\n"),
            "python3 -m in shell": ("helper.sh", "#!/bin/sh\npython3 -I -m openai api chat.completions.create\n"),
            "curl bare api path": ("fetch.sh", "#!/bin/sh\ncurl -s \"$BASE/v1/chat/completions\" -d @body.json\n"),
            "kimi argv": ("helper.py", "import subprocess\nsubprocess.run(['kimi', '--print', '-p', 'hi'])\n"),
            "zcode launcher": ("helper.sh", "#!/bin/sh\n/usr/local/bin/zcode app-server\n"),
            "agy argv": ("helper.py", "import subprocess\nsubprocess.run(['agy', '-p', 'hi'])\n"),
            "antigravity binary": ("helper.sh", "#!/bin/sh\n/usr/local/bin/antigravity acp\n"),
            "gemini api url": ("helper.py", "URL = 'http://proxy.internal/v1beta/models/m:streamGenerateContent'\n"),
            "gemini api key": ("helper.py", "import os\nkey = os.environ['GEMINI_API_KEY']\n"),
            "gemini base url": ("helper.sh", "#!/bin/sh\necho \"$GOOGLE_GEMINI_BASE_URL\"\n"),
            "pi in shell": ("helper.sh", "#!/bin/sh\npi --offline -p < prompt.md\n"),
            "npx kimi-code": ("helper.sh", "#!/bin/sh\nnpx -y @moonshot-ai/kimi-code@2.1.1 --print hi\n"),
            "npx scoped qwen-code": ("helper.sh", "#!/bin/sh\nnpx @qwen-code/qwen-code -p hi\n"),
            "npx pi-coding-agent": ("helper.sh", "#!/bin/sh\nnpx @earendil-works/pi-coding-agent -p hi\n"),
            "npx opencode-linux-x64": ("helper.sh", "#!/bin/sh\nnpx opencode-linux-x64@1.19.0 run hi\n"),
            "npx opencode-linux-arm64": ("helper.sh", "#!/bin/sh\nnpx opencode-linux-arm64@1.19.0 run hi\n"),
            "anthropic auth token": ("helper.py", "import os\ntoken = os.environ.get('ANTHROPIC_AUTH_TOKEN')\n"),
            "rsi-agent api key": ("helper.sh", "#!/bin/sh\necho \"$RSI_AGENT_API_KEY\" >/dev/null\n"),
        }
        for label, (name, text) in cases.items():
            with self.subTest(label):
                path = self.task / "tests" / name
                original = path.read_text() if path.exists() else None
                path.write_text(text)
                try:
                    self.assertIn("PUBLIC_SCIENCE_DIRECT_MODEL_CALL", self.codes()[0])
                finally:
                    path.unlink()
                    if original is not None:
                        path.write_text(original)
                        path.chmod(0o755)

    def test_warnings(self) -> None:
        for text in ("import socket\n", "import importlib\nname = 'x'\nimportlib.import_module(name)\n"):
            with self.subTest(text=text):
                (self.task / "tests/helper.py").write_text(text)
                errors, warnings = self.codes()
                self.assertNotIn("PUBLIC_SCIENCE_DIRECT_MODEL_CALL", errors)
                self.assertIn("PUBLIC_SCIENCE_DIRECT_MODEL_CALL", warnings)

    def test_negatives(self) -> None:
        (self.task / "tests/reviewer.md").write_text(
            "# Reviewer\nAn Agent such as codex or claude may review; never call https://api.openai.com/v1/responses.\n"
        )
        (self.task / "tests/helper.py").write_text(
            "claude_score = 1\ncodex = 'a word'\nprint('the goose model is a fixture')\n"
        )
        errors, warnings = self.codes()
        self.assertEqual(errors, set())
        self.assertNotIn("PUBLIC_SCIENCE_DIRECT_MODEL_CALL", warnings)

    def test_data_literals_are_not_commands(self) -> None:
        (self.task / "tests/helper.py").write_text(
            "import subprocess\n"
            "SPECIES = ['goose', 'duck']\nTELESCOPES = ('gemini', 'keck')\nMODELS = ['qwen', 'llama']\n"
            "subprocess.run(['python3', '-I', 'check.py', *SPECIES])\n"
            "subprocess.run(['echo', 'claude', 'codex'])\n"
            "CONSTANTS = ['pi', 'e']\nAGENTS = ('kimi-code', 'zcode', 'opencode', 'agy', 'antigravity')\n"
        )
        (self.task / "tests/helper.sh").write_text(
            "#!/bin/sh\necho gemini qwen | sort\nprintf '%s' codex\necho kimi zcode pi\n"
        )
        errors, warnings = self.codes()
        self.assertEqual(errors, set())
        self.assertNotIn("PUBLIC_SCIENCE_DIRECT_MODEL_CALL", warnings)

    def test_a_bare_api_path_is_only_a_warning(self) -> None:
        (self.task / "tests/helper.py").write_text("DATA = '/opt/science/data/v1/models/ising.json'\n")
        errors, warnings = self.codes()
        self.assertEqual(errors, set())
        self.assertIn("PUBLIC_SCIENCE_DIRECT_MODEL_CALL", warnings)

    def test_wrapped_rsi_agent_calls_are_recognised(self) -> None:
        checker = load(CHECKER, "public_science_checker_wrapped")
        tests = self.tmp / "own-judge"
        tests.mkdir()
        (tests / "run.sh").write_text(
            "#!/bin/sh\ntimeout 600 /usr/local/bin/rsi-agent exec --prompt-file p.md --output o.json\n"
        )
        self.assertEqual(checker.scan_model_access(tests).rsi_agent_calls, {"tests/run.sh"})

    def test_the_library_passes_the_scan(self) -> None:
        checker = load(CHECKER, "public_science_checker_scan")
        scan = checker.scan_model_access(self.task / "tests")
        self.assertEqual(scan.findings, [])
        only = self.tmp / "library-only"
        only.mkdir()
        shutil.copyfile(LIBRARY, only / "science_judge.py")
        self.assertEqual(checker.scan_model_access(only).findings, [])


class CompositionTest(unittest.TestCase):
    """science-task-agent extends the sibling's upstream validator; guard the seam."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="public-science-composition-"))
        self.task = write_package(self.tmp)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp)

    def test_upstream_alone_rejects_a_science_package(self) -> None:
        errors = {f.code for f in UPSTREAM.Validator(self.task).validate() if f.severity == "ERROR"}
        self.assertLessEqual({"TAXONOMY_INVALID", "JUDGE_VISIBILITY_PUBLIC", "JUDGE_METADATA_NOT_GENERAL"}, errors)

    def test_superseded_codes_still_exist_upstream(self) -> None:
        source = (SKILLS / "task-validation/scripts/task_checks.py").read_text(encoding="utf-8")
        for profile, rules in VALIDATOR.SUPERSEDED.items():
            for code in rules:
                with self.subTest(profile=profile, code=code):
                    self.assertIn(f'"{code}"', source)

    def test_removed_findings_are_declared(self) -> None:
        validator = VALIDATOR.Validator(self.task)
        validator.validate()
        self.assertEqual(validator.profile, "public")
        self.assertTrue(validator.superseded)
        self.assertLessEqual({f.code for f in validator.superseded}, set(VALIDATOR.SUPERSEDED["public"]))
        upstream = {(f.code, f.path) for f in UPSTREAM.Validator(self.task).validate()}
        self.assertLessEqual({(f.code, f.path) for f in validator.superseded}, upstream)

    def test_ml_package_is_not_a_science_task(self) -> None:
        task = self.tmp / "representative-task"
        shutil.copytree(Path(__file__).resolve().parent / "fixtures" / "representative-task", task)
        findings = VALIDATOR.Validator(task).validate()
        self.assertEqual({f.code for f in findings if f.severity == "ERROR"}, {"SCIENCE_PROFILE_MISSING"})
        self.assertFalse([f for f in UPSTREAM.Validator(task).validate() if f.severity == "ERROR"])

    def test_skill_without_its_sibling_exits_2(self) -> None:
        lonely = self.tmp / "skills" / "science-task-agent"
        shutil.copytree(SKILL, lonely, ignore=shutil.ignore_patterns("__pycache__"))
        run = subprocess.run(
            [sys.executable, "-B", str(lonely / "scripts" / "validate_task.py"), str(self.task)],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(run.returncode, 2, run.stdout + run.stderr)
        self.assertIn("science-task-agent needs task-validation beside it", run.stderr)

    def test_cli_reports_the_profile(self) -> None:
        run = subprocess.run(
            [sys.executable, "-B", str(SCRIPT), str(self.task), "--json"],
            capture_output=True, text=True, check=False,
        )
        payload = json.loads(run.stdout)
        self.assertEqual((payload["profile"], payload["errors"]), ("public", 0), run.stdout)
        self.assertEqual(payload["public_science"]["rubric_count"], 2)


class RetiredScienceProfileTest(unittest.TestCase):
    def test_retired_profiles_are_rejected_without_dispatch(self) -> None:
        for profile in ("adapter", "checker"):
            with self.subTest(profile=profile), tempfile.TemporaryDirectory() as tmp:
                task = Path(tmp) / "task"
                shutil.copytree(Path(__file__).resolve().parent / "fixtures" / "representative-task", task)
                config = task / "task.toml"
                config.write_text(config.read_text().replace('category = "ML"', 'category = "Science"'))
                if profile == "adapter":
                    (task / "science-adapter.json").write_text("{}")
                else:
                    config.write_text(config.read_text().replace('subcategory = "Training"', 'subcategory = "Physics"\nscience_track = "checker"'))
                validator = VALIDATOR.Validator(task)
                findings = validator.validate()
                self.assertIn("SCIENCE_PROFILE_UNSUPPORTED", {f.code for f in findings})
                self.assertNotIn("SCIENCE_PROFILE_MISSING", {f.code for f in findings})
                self.assertIsNone(validator.profile)
                self.assertIsNone(validator.public_science_report)
                self.assertIsNone(validator.science_report)


INLINE_LINK = re.compile(r"\[[^\]]+\]\(([^)]+)\)")


class SkillPortabilityTest(unittest.TestCase):
    def test_markdown_links_stay_inside_declared_skill_dependencies(self) -> None:
        skill, sibling = SKILL.resolve(), SIBLING.resolve()
        auditor = (SKILLS / "trajectory-auditor").resolve()
        for markdown in skill.rglob("*.md"):
            for target in INLINE_LINK.findall(markdown.read_text(encoding="utf-8")):
                if target.startswith("#") or re.match(r"^[A-Za-z][A-Za-z0-9+.-]*:", target):
                    continue
                relative = target.split("#", 1)[0]
                if not relative:
                    continue
                resolved = (markdown.parent / relative).resolve()
                with self.subTest(markdown=markdown.name, target=target):
                    self.assertTrue(any(resolved.is_relative_to(root) for root in (skill, sibling, auditor, (SKILLS / "rsi-proposal-interview").resolve())))
                    self.assertTrue(resolved.exists())


if __name__ == "__main__":
    unittest.main()
