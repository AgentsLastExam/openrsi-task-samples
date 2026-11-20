#!/usr/bin/env python3
"""Read-only Science validation with independent route orchestration.

Shared task-file checks live in task-validation. Benchmark owns its metric,
proposal and taxonomy checks; Discovery retains the scientific rubric checks.
Neither route invokes the General validator.
"""

from __future__ import annotations

import importlib.util
import json
import re
import subprocess
import sys
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path
from typing import Any

SIBLING_MISSING = (
    "science-task-agent needs task-validation beside it in the same skills directory"
)
SCRIPTS = Path(__file__).resolve().parent
SIBLING_VALIDATOR = Path(__file__).resolve().parents[2] / "task-validation/scripts/task_checks.py"


def _load(path: Path, name: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    # dataclasses resolve string annotations through sys.modules.
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(name, None)
        raise
    return module


def _load_sibling() -> Any:
    if not SIBLING_VALIDATOR.is_file():
        if __name__ == "__main__":
            sys.stderr.write(SIBLING_MISSING + "\n")
            raise SystemExit(2)
        raise ImportError(SIBLING_MISSING)
    return _load(SIBLING_VALIDATOR, "_science_task_agent_harbor_base")


base = _load_sibling()
Finding = base.Finding


def public_science_checker() -> Any:
    """The public science checker (public Judge with model access)."""
    return _load(SCRIPTS / "validate_public_science.py", "rsi_public_science_checker")


# Science instruction headings; "## Submission checklist" stays the sibling's
# INSTRUCTION_SUBMISSION_CHECKLIST_MISSING.
PUBLIC_SCIENCE_SECTIONS = {
    "## Objective and scope": "INSTRUCTION_SCIENCE_OBJECTIVE_MISSING",
    "## Workspace and candidate": "INSTRUCTION_SCIENCE_WORKSPACE_MISSING",
    "## Evidence and methods": "INSTRUCTION_SCIENCE_EVIDENCE_MISSING",
    "## Judge procedure": "INSTRUCTION_SCIENCE_JUDGE_MISSING",
    "## Integrity": "INSTRUCTION_SCIENCE_INTEGRITY_MISSING",
    "## Submission and feedback": "INSTRUCTION_SCIENCE_SUBMISSION_MISSING",
}
# clean_image is known so that validate_public_science.py can say what it does
# on a public Judge (PUBLIC_SCIENCE_CLEAN_IMAGE) instead of "unknown".
PUBLIC_JUDGE_KEYS = {
    "gpus", "visibility", "model_access", "judge_model", "judge_model_effort", "clean_image",
    "max_submissions",
}
# A budget of 1 is one final judge, which RSI-Harness refuses with model_access.
SUBMISSION_BUDGET_RULE = "must be an integer of at least 2 (1 is one final judge, refused with model_access)"
Predicate = Callable[["ScienceValidator", Any], bool]


def _always(_validator: "ScienceValidator", _finding: Any) -> bool:
    return True


def _valid_public_copy(validator: "ScienceValidator", finding: Any) -> bool:
    if validator.profile == "public" and validator._judge().get("visibility", "hidden") == "hidden":
        checker = public_science_checker()
        relative = Path(finding.path).relative_to("environment/science-public") if str(finding.path).startswith("environment/science-public/") else None
        if relative is not None and relative.as_posix() in checker.PUBLIC_STANDARD_FILES:
            exported = validator.task_dir / finding.path
            source = validator.task_dir / "tests" / relative
            try:
                return (not exported.is_symlink() and not source.is_symlink()
                        and exported.is_file() and source.is_file()
                        and exported.read_bytes() == source.read_bytes())
            except OSError:
                return False
    return False


# The sibling findings each profile replaces. A code maps to a predicate on
# the finding; only matching findings are removed, and each has a science
# replacement check in this module.
SUPERSEDED: dict[str, dict[str, Predicate]] = {
    "public": {
        "ENVIRONMENT_PRIVATE_MATERIAL": _valid_public_copy,
        "README_MAX_SUBMISSIONS": _always,
        "JUDGE_VISIBILITY_PUBLIC": _always,
        "JUDGE_METADATA_NOT_GENERAL": _always,
        "INSTRUCTION_WORKSPACE_MISSING": _always,
        "INSTRUCTION_BASELINE_MISSING": _always,
        "INSTRUCTION_RESEARCH_LOOP_MISSING": _always,
        "INSTRUCTION_EDITABLE_SCOPE_MISSING": _always,
        "INSTRUCTION_FIXED_SCOPE_MISSING": _always,
        "INSTRUCTION_EVALUATION_MISSING": _always,
        "INSTRUCTION_BASELINE_INCOMPLETE": _always,
    },
    "benchmark": {},
}


class ScienceValidator(base.TaskChecks):
    def __init__(
        self,
        task_dir: Path,
        *,
        source_contract: Path | None = None,
        source_proposal: Path | None = None,
    ) -> None:
        super().__init__(task_dir)
        self.source_contract = source_contract
        self.source_proposal = source_proposal
        self.profile: str | None = None
        self.science_report: dict[str, Any] | None = None
        self.public_science_report: dict[str, Any] | None = None
        self.superseded: list[Any] = []

    def validate(self) -> list[Any]:
        if not self.task_dir.is_dir():
            self.error("TASK_DIR_MISSING", self.task_dir, "task directory does not exist")
            return self.findings
        self._required_paths()
        self._load_config()
        self.profile = self._detect_profile()
        if self.config:
            self._task_config()
        self._package_files()
        self._instruction()
        self._environment()
        self._verifier()
        self._solution()
        self._readme()
        self._operator_policy()
        self._shared_references()
        if not self.task_dir.is_dir():
            return self._sorted()
        if self.source_proposal is not None and self.profile != "benchmark":
            self.error("BENCHMARK_TRACK", self.task_dir / "task.toml",
                       "approved Benchmark proposal requires the Benchmark task profile")
        if self.profile is None:
            if any(f.code == "SCIENCE_PROFILE_UNSUPPORTED" for f in self.findings):
                return self._sorted()
            self.error(
                "SCIENCE_PROFILE_MISSING",
                self.task_dir,
                "not a science task; validate with harbor-task-agent",
            )
            return self._sorted()
        rules = SUPERSEDED[self.profile]
        kept, removed = [], []
        for finding in self.findings:
            predicate = rules.get(finding.code)
            (removed if predicate is not None and predicate(self, finding) else kept).append(finding)
        self.findings = kept
        self.superseded = removed
        if self.profile == "public":
            self._public_science()
        elif self.profile == "benchmark":
            self._benchmark_science()
        return self._sorted()

    def _sorted(self) -> list[Any]:
        return sorted(self.findings, key=lambda item: (item.severity != "ERROR", item.path, item.code))

    # -- profile -------------------------------------------------------------

    def _metadata(self) -> dict[str, Any]:
        metadata = self.config.get("metadata", {}) if isinstance(self.config, dict) else {}
        return metadata if isinstance(metadata, dict) else {}

    def _judge(self) -> dict[str, Any]:
        harness = self._metadata().get("rsi_harness", {})
        judge = harness.get("verifier", {}) if isinstance(harness, dict) else {}
        return judge if isinstance(judge, dict) else {}

    def _detect_profile(self) -> str | None:
        if (self.task_dir / "science-adapter.json").exists() or self._metadata().get("science_track") == "checker":
            self.error("SCIENCE_PROFILE_UNSUPPORTED", self.task_dir,
                       "adapter and checker profiles are retired; use an approved Scientific Discovery or Benchmark proposal")
            return None
        if self._metadata().get("science_track") == "benchmark":
            return "benchmark"
        if self._metadata().get("category") == "Science" or (
            self._judge().get("visibility") == "public" and (self.task_dir / "tests" / "rubrics.json").is_file()
        ):
            return "public"
        return None

    def _taxonomy(self) -> None:
        if self.profile is None:
            return
        metadata = self._metadata()
        subcategory = metadata.get("subcategory")
        if metadata.get("category") != "Science" or not isinstance(subcategory, str) or not subcategory.strip():
            self.error(
                "TAXONOMY_INVALID",
                self.task_dir / "task.toml",
                "science tasks require category Science and a nonempty discipline subcategory",
            )

    def _benchmark_science(self) -> None:
        module = _load(SCRIPTS / "validate_benchmark.py", "rsi_benchmark_checker")
        self.science_report, findings = module.validate(
            self.task_dir, self.config, self.source_proposal,
            shell_commands=self._shell_commands,
        )
        for finding in findings:
            self.error(finding["code"], self.task_dir / finding["path"], finding["message"])

    # -- public profile ------------------------------------------------------

    def _optional_submission_cap(self) -> None:
        """Public science defaults to no cap; validate only supplied CLI values."""
        path = self.task_dir / "README.md"
        text = self._read(path)
        if text is None:
            return
        for command in self._shell_commands(text):
            for index, token in enumerate(command):
                if token == "--max-submissions":
                    value = command[index + 1] if index + 1 < len(command) else ""
                elif token.startswith("--max-submissions="):
                    value = token.partition("=")[2]
                else:
                    continue
                if not re.fullmatch(r"[0-9]+", value) or int(value) <= 1:
                    self.error(
                        "README_MAX_SUBMISSIONS", path,
                        f"an explicit --max-submissions cap {SUBMISSION_BUDGET_RULE}",
                    )

    def _public_science(self) -> None:
        self._optional_submission_cap()
        path = self.task_dir / "task.toml"
        judge = self._judge()
        if set(judge) - PUBLIC_JUDGE_KEYS:
            self.error("JUDGE_METADATA_INVALID", path, "unknown RSI-Harness verifier metadata")
        budget = judge.get("max_submissions")
        if budget is not None and (type(budget) is not int or budget < 2):
            self.error(
                "JUDGE_MAX_SUBMISSIONS_INVALID", path,
                f"[metadata.rsi_harness.verifier].max_submissions {SUBMISSION_BUDGET_RULE}",
            )
        if "model_access" in judge and type(judge["model_access"]) is not bool:
            self.error(
                "JUDGE_MODEL_ACCESS_INVALID",
                path,
                "[metadata.rsi_harness.verifier].model_access must be a boolean",
            )
        self.public_science_report, findings = public_science_checker().validate(
            self.task_dir,
            self.config,
            self.source_contract,
            shell_commands=self._shell_commands,
        )
        for finding in findings:
            self._add(finding["severity"], finding["code"], self.task_dir / finding["path"], finding["message"])
        self._public_instruction()
        readme = self._read(self.task_dir / "README.md")
        direction = self.public_science_report.get("score_direction", "maximize")
        if readme is not None and not re.search(rf"--score-direction\s+{re.escape(direction)}\b", readme):
            self.error(
                "README_SCORE_DIRECTION",
                self.task_dir / "README.md",
                f"the Science run command must use --score-direction {direction}",
            )

    def _public_instruction(self) -> None:
        path = self.task_dir / "instruction.md"
        text = self._read(path)
        if text is None:
            return
        for heading, code in PUBLIC_SCIENCE_SECTIONS.items():
            if not re.search(rf"^{re.escape(heading)}\s*$", text, re.MULTILINE):
                self.warning(code, path, f"consider including {heading!r}")
        hidden = self._judge().get("visibility", "hidden") == "hidden"
        if hidden:
            if "rsi-submit" not in text:
                self.warning("INSTRUCTION_SCIENCE_REFERENCE_MISSING", path, "explain rsi-submit and its feedback")
            return
        rubric_path = "/tests/rubrics.json"
        required = [(rubric_path, f"the public rubrics at {rubric_path}"),
                    ("rsi-submit", "how to submit with rsi-submit")]
        if not hidden:
            required.append(("--recompute", "the --recompute preview command"))
        for needle, what in required:
            if needle not in text:
                self.warning("INSTRUCTION_SCIENCE_REFERENCE_MISSING", path, f"public science instructions should name {what}")


Validator = ScienceValidator


def build_parser() -> Any:
    parser = base.build_parser()
    parser.description = __doc__.splitlines()[0]
    parser.add_argument(
        "--source-contract",
        type=Path,
        help="compare tests/science-contract.yaml byte-for-byte against the supplied immutable source",
    )
    parser.add_argument("--source-proposal", type=Path,
        help="compare Benchmark tests/proposal.md byte-for-byte with the approved proposal")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    validator = ScienceValidator(
        args.task_dir,
        source_contract=args.source_contract,
        source_proposal=args.source_proposal,
    )
    findings = validator.validate()
    compiler = {"status": "not-requested", "detail": ""}
    if args.harness_root is not None:
        try:
            status, detail = base.run_compiler(validator.task_dir, args.harness_root)
        except (OSError, subprocess.SubprocessError) as error:
            status, detail = "failed", str(error)
        compiler = {"status": status, "detail": detail}
        if status != "passed":
            validator.error("HARNESS_COMPILE_FAILED", validator.task_dir, detail or "RSI-Harness compiler failed")
            findings = validator._sorted()
        elif (policy := base._operator_policy_result(detail)).startswith("invalid"):
            validator.error("SANDBOX_POLICY_INVALID", validator.task_dir / base.OPERATOR_POLICY,
                            policy.removeprefix("invalid: "))
            findings = validator._sorted()
    errors = sum(item.severity == "ERROR" for item in findings)
    warnings = sum(item.severity == "WARNING" for item in findings)
    payload: dict[str, Any] = {
        "ok": errors == 0 and compiler["status"] != "failed",
        "task_dir": str(validator.task_dir),
        "profile": validator.profile,
        "errors": errors,
        "warnings": warnings,
        "findings": [asdict(item) for item in findings],
        "superseded": [asdict(item) for item in validator.superseded],
        "compiler": compiler,
    }
    if validator.science_report is not None:
        payload["science"] = validator.science_report
    if validator.public_science_report is not None:
        payload["public_science"] = validator.public_science_report
    if args.json_output:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        for item in findings:
            print(f"{item.severity} {item.code} {item.path}: {item.message}")
        print(f"Static validation: {errors} error(s), {warnings} warning(s)")
        if validator.profile == "benchmark":
            print("Science Benchmark: verified metric evaluator; static checks only")
        if validator.public_science_report is not None:
            report = validator.public_science_report
            sources = report.get("sources", {})
            print(
                f"Public science profile: {report['rubric_count']} rubrics; "
                f"{sources.get('entries', 0)} source entries ({sources.get('unresolved', 0)} unresolved); "
                "scientific_completion=not_evaluated (authoring checks only)"
            )
        if compiler["status"] != "not-requested":
            print(f"RSI-Harness compiler: {compiler['status']}")
            if compiler["detail"]:
                print(compiler["detail"])
    return 0 if payload["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
