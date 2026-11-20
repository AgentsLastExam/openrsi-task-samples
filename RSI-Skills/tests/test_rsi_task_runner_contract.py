from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / ".agents" / "skills" / "rsi-task-runner"


def normalized(relative: str) -> str:
    return " ".join((PACKAGE / relative).read_text(encoding="utf-8").split())


class RSITaskRunnerContract(unittest.TestCase):
    def test_package_contains_portable_workflow_reference(self) -> None:
        self.assertTrue((PACKAGE / "SKILL.md").is_file())
        self.assertTrue((PACKAGE / "references" / "run-workflow.md").is_file())
        self.assertTrue((PACKAGE / "scripts" / "check_runtime_env.py").is_file())

    def test_runtime_environment_preflight_reports_only_missing_required_names(self) -> None:
        task_toml = """\
[environment.env]
SAMBANOVA_API_KEY = "${SAMBANOVA_API_KEY}"
OPTIONAL_CACHE = "${OPTIONAL_CACHE:-/tmp/cache}"

[verifier.env]
JUDGE_TOKEN = "${JUDGE_API_KEY}"
"""
        script = PACKAGE / "scripts" / "check_runtime_env.py"
        with tempfile.TemporaryDirectory() as tmp:
            task = Path(tmp)
            (task / "task.toml").write_text(task_toml, encoding="utf-8")
            environment = os.environ.copy()
            environment.pop("SAMBANOVA_API_KEY", None)
            environment.pop("JUDGE_API_KEY", None)

            missing = subprocess.run(
                [sys.executable, str(script), str(task), "--json"],
                check=False,
                capture_output=True,
                text=True,
                env=environment,
            )

            self.assertEqual(missing.returncode, 2)
            self.assertEqual(
                json.loads(missing.stdout),
                {
                    "missing": [
                        {"name": "JUDGE_API_KEY", "phases": ["verifier"]},
                        {
                            "name": "SAMBANOVA_API_KEY",
                            "phases": ["agent", "verifier"],
                        },
                    ],
                    "ok": False,
                },
            )
            self.assertNotIn("secret", missing.stdout.casefold())

            environment["SAMBANOVA_API_KEY"] = "work-secret"
            environment["JUDGE_API_KEY"] = "judge-secret"
            ready = subprocess.run(
                [sys.executable, str(script), str(task), "--json"],
                check=False,
                capture_output=True,
                text=True,
                env=environment,
            )

            self.assertEqual(ready.returncode, 0)
            self.assertEqual(json.loads(ready.stdout), {"missing": [], "ok": True})
            self.assertNotIn("work-secret", ready.stdout)
            self.assertNotIn("judge-secret", ready.stdout)

    def test_runtime_environment_preflight_requires_a_policy_for_sandbox_tasks(self) -> None:
        script = PACKAGE / "scripts" / "check_runtime_env.py"
        with tempfile.TemporaryDirectory() as tmp:
            task = Path(tmp)
            policy = task / "operator-policy.toml"
            policy.write_text("version = 2\n", encoding="utf-8")

            def check(*options: str) -> tuple[int, dict]:
                result = subprocess.run(
                    [sys.executable, str(script), str(task), "--json", *options],
                    check=False,
                    capture_output=True,
                    text=True,
                )
                return result.returncode, json.loads(result.stdout)

            (task / "task.toml").write_text("[environment]\n", encoding="utf-8")
            self.assertEqual(check(), (0, {"missing": [], "ok": True}))

            (task / "task.toml").write_text(
                "[metadata.rsi_harness.sandbox]\nversion = 2\n", encoding="utf-8"
            )
            code, payload = check()
            self.assertEqual(code, 2)
            self.assertIn("--sandbox-policy", payload["sandbox_policy"])
            code, payload = check("--sandbox-policy", str(task / "absent.toml"))
            self.assertEqual(code, 2)
            self.assertIn("not a readable file", payload["sandbox_policy"])
            self.assertEqual(
                check("--sandbox-policy", str(policy)),
                (0, {"missing": [], "ok": True}),
            )

    def test_agent_table_lists_every_harness_agent(self) -> None:
        contract = normalized("SKILL.md")

        for agent in ("codex", "claude-code", "qwen-code", "kimi-code", "opencode", "zcode", "pi", "antigravity"):
            self.assertIn(f"`{agent}`", contract)
        self.assertIn("RSI_AGENT_CONTEXT_WINDOW", contract)
        self.assertIn("Sandbox policy: <path, reviewed> | none", contract)

    def test_repository_readme_lists_the_skill(self) -> None:
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("`rsi-task-runner`", readme)

    def test_run_budget_requires_explicit_confirmation(self) -> None:
        contract = normalized("SKILL.md")

        self.assertIn("--timeout", contract)
        self.assertIn("--max-submissions", contract)
        self.assertIn("explicit confirmation", contract)
        self.assertIn("Agent-phase wall-clock", contract)
        self.assertIn("not a total end-to-end timeout", contract)
        self.assertIn("does not by itself terminate the Agent", contract)
        self.assertIn("a budget of 1 is one final judge", contract.casefold())
        self.assertIn("`[metadata.rsi_harness.verifier].max_submissions`", contract)
        self.assertIn("unlimited", contract)

    def test_submission_budget_is_unlimited_by_default(self) -> None:
        contract = normalized("SKILL.md").casefold()

        self.assertIn("omit `--max-submissions` by default", contract)
        self.assertIn("only when the user explicitly requests a finite cap", contract)
        self.assertIn("do not ask the user to choose a submission cap", contract)

    def test_agent_timeout_is_user_overridable_and_judge_timeout_is_task_owned(self) -> None:
        contract = normalized("SKILL.md").casefold()
        workflow = normalized("references/run-workflow.md").casefold()

        self.assertIn("user-supplied `--timeout`", contract)
        self.assertIn("`[agent].timeout_sec`", contract)
        self.assertIn("never silently accept the 60-second harness fallback", contract)
        self.assertIn("`[verifier].timeout_sec` remains task-owned", workflow)

    def test_codex_and_claude_code_defaults_are_exact(self) -> None:
        contract = normalized("SKILL.md").casefold()

        self.assertIn("--agent codex --model gpt-6-astra --reasoning-effort max", contract)
        self.assertIn(
            "--agent claude-code --model claude-opus-5-5 --reasoning-effort max",
            contract,
        )
        self.assertNotIn("claude_code_effort_level", contract)
        self.assertIn("native `--effort max`", contract)

    def test_run_command_keeps_the_readme_score_direction(self) -> None:
        contract = normalized("SKILL.md")
        workflow = normalized("references/run-workflow.md")

        self.assertIn("Score: <primary reward>, <maximize|minimize>", contract)
        self.assertIn("`--score-direction` into the exact command", workflow)

    def test_raw_trajectory_stays_under_the_repository_log_root(self) -> None:
        workflow = normalized("references/run-workflow.md").casefold()

        self.assertIn("<repository>/logs", workflow)
        self.assertIn(
            "<repository>/logs/runs/<run-id>/<task-id>/agent_output.txt",
            workflow,
        )
        self.assertIn("raw trajectory", workflow)
        self.assertIn("do not create a second trajectory copy", workflow)

    def test_harness_is_read_only_and_repairs_are_task_local(self) -> None:
        contract = normalized("SKILL.md")
        workflow = normalized("references/run-workflow.md")

        for body in (contract, workflow):
            self.assertIn("RSI-Harness", body)
            self.assertIn("read-only", body)
            self.assertIn("task-local", body)
        self.assertIn("Harness defect", workflow)
        self.assertIn("stop and report", workflow)

    def test_runtime_roots_stay_outside_the_harness_tree(self) -> None:
        workflow = normalized("references/run-workflow.md")

        self.assertIn("--data-root", workflow)
        self.assertIn("--logs-root", workflow)
        self.assertIn("outside RSI-Harness", workflow)

    def test_semantic_changes_require_separate_approval(self) -> None:
        workflow = normalized("references/run-workflow.md")

        for boundary in (
            "instruction",
            "editable surface",
            "Verifier",
            "reward",
            "GPU",
            "network",
            "submission policy",
            "research question",
        ):
            self.assertIn(boundary, workflow)
        self.assertIn("separate approval", workflow)

    def test_sudo_and_cleanup_fail_closed(self) -> None:
        contract = normalized("SKILL.md").lower()
        workflow = normalized("references/run-workflow.md")

        self.assertIn("never request or capture a sudo password", contract)
        self.assertIn("sudo -n", workflow)
        self.assertIn("never run destructive cleanup automatically", contract)
        self.assertIn("--delete-workspace", workflow)
        self.assertIn("explicit confirmation", workflow)

    def test_scope_excludes_blue_vela_generation_and_deep_audit(self) -> None:
        contract = normalized("SKILL.md")

        self.assertIn("Do not use this skill for Blue Vela", contract)
        self.assertIn("task generation", contract)
        self.assertIn("baseline validation", contract)
        self.assertIn("deep trajectory audit", contract)


if __name__ == "__main__":
    unittest.main(verbosity=2)
