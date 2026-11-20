#!/usr/bin/env python3
"""Read-only static validation for RSI-Harness AutoResearch Harbor tasks."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

_SHARED = Path(__file__).resolve().parents[2] / "task-validation/scripts/task_checks.py"
if not _SHARED.is_file():
    raise ImportError("install task-validation beside this skill")
_spec = importlib.util.spec_from_file_location("_shared_task_checks", _SHARED)
_checks = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = _checks
_spec.loader.exec_module(_checks)
# Preserve the public utility API for existing callers.
globals().update({k: v for k, v in vars(_checks).items() if not k.startswith("__")})

class Validator(_checks.TaskChecks):
    def validate(self) -> list[Finding]:
        if not self.task_dir.is_dir():
            self.error(
                "TASK_DIR_MISSING", self.task_dir, "task directory does not exist"
            )
            return self.findings
        self._required_paths()
        self._load_config()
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
        return self.sorted_findings()


    def _taxonomy(self) -> None:
        metadata = self.config.get("metadata", {})
        if not isinstance(metadata, dict):
            metadata = {}
        path = self.task_dir / "task.toml"
        if (
            metadata.get("category") != "ML"
            or metadata.get("subcategory") not in ML_SUBCATEGORIES
        ):
            self.error(
                "TAXONOMY_INVALID",
                path,
                "AutoResearch tasks require category ML and subcategory Training, Inference, Evaluation, or Kernels",
            )


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    validator = Validator(args.task_dir)
    findings = validator.validate()
    compiler = {"status": "not-requested", "detail": ""}
    if args.harness_root is not None:
        try:
            status, detail = run_compiler(validator.task_dir, args.harness_root)
        except (OSError, subprocess.SubprocessError) as error:
            status, detail = "failed", str(error)
        compiler = {"status": status, "detail": detail}
        if status != "passed":
            validator.error(
                "HARNESS_COMPILE_FAILED",
                validator.task_dir,
                detail or "RSI-Harness compiler failed",
            )
        elif (policy := _operator_policy_result(detail)).startswith("invalid"):
            validator.error(
                "SANDBOX_POLICY_INVALID",
                validator.task_dir / OPERATOR_POLICY,
                policy.removeprefix("invalid: "),
            )
        findings = validator.sorted_findings()
    errors = sum(item.severity == "ERROR" for item in findings)
    warnings = sum(item.severity == "WARNING" for item in findings)
    payload = {
        "ok": errors == 0 and compiler["status"] != "failed",
        "task_dir": str(validator.task_dir),
        "errors": errors,
        "warnings": warnings,
        "findings": [asdict(item) for item in findings],
        "compiler": compiler,
    }
    if args.json_output:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        for item in findings:
            print(f"{item.severity} {item.code} {item.path}: {item.message}")
        print(f"Static validation: {errors} error(s), {warnings} warning(s)")
        if compiler["status"] != "not-requested":
            print(f"RSI-Harness compiler: {compiler['status']}")
            if compiler["detail"]:
                print(compiler["detail"])
    return 0 if payload["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
