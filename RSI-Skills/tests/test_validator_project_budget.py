from __future__ import annotations

import json
import subprocess
import sys
import unittest
from pathlib import Path


SCRIPT = (
    Path(__file__).resolve().parents[1]
    / ".agents/skills/harbor-task-validator/scripts/project_budget.py"
)


class ProjectBudgetTests(unittest.TestCase):
    def project(self, *extra: str, json_output: bool = True) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                sys.executable, str(SCRIPT),
                "--unit-seconds", "3600", "--full-units", "1",
                "--work-seconds", "3600", "--agent-timeout", "36000",
                "--verifier-timeout", "7200",
                *(["--json"] if json_output else []), *extra,
            ],
            capture_output=True, text=True, check=False, timeout=10,
        )

    def test_four_hour_cycle_needs_more_than_default_day_for_ten_loops(self) -> None:
        for budget, rounds, passes in (("86400", 6.0, False), ("172800", 12.0, True)):
            with self.subTest(budget=budget):
                completed = self.project("--work-seconds", "10800", "--agent-timeout", budget)
                report = json.loads(completed.stdout)
                self.assertEqual(report["rounds_24h"], 6.0)
                self.assertEqual(report["rounds_R"], rounds)
                self.assertEqual(report["judgments"]["A_iteration_budget"]["required"], 6)
                self.assertTrue(report["judgments"]["A_iteration_budget"]["pass"])
                self.assertIs(report["judgments"]["A_total_loops"]["pass"], passes)
                self.assertIs(report["overall"], passes)
                self.assertEqual(completed.returncode, 0 if passes else 1)

    def test_longer_budget_does_not_relax_unflagged_daily_cadence(self) -> None:
        completed = self.project("--work-seconds", "12600", "--agent-timeout", "172800")
        report = json.loads(completed.stdout)
        self.assertEqual(report["rounds_24h"], 5.3)
        self.assertEqual(report["rounds_R"], 10.7)
        self.assertFalse(report["judgments"]["A_iteration_budget"]["pass"])
        self.assertTrue(report["judgments"]["A_total_loops"]["pass"])
        self.assertEqual(completed.returncode, 1)

    def test_cadence_uses_unrounded_values_at_four_hour_boundary(self) -> None:
        completed = self.project(
            "--unit-seconds", "3600.001", "--work-seconds", "10800",
            "--agent-timeout", "172800",
        )
        report = json.loads(completed.stdout)
        self.assertEqual(report["rounds_24h"], 6.0)
        self.assertFalse(report["judgments"]["A_iteration_budget"]["pass"])
        self.assertTrue(report["judgments"]["A_total_loops"]["pass"])
        self.assertEqual(completed.returncode, 1)

    def test_parallel_candidates_do_not_replace_adaptive_loops(self) -> None:
        completed = self.project(
            "--work-seconds", "7200", "--agent-timeout", "86400",
            "--candidates-per-round", "4",
        )
        report = json.loads(completed.stdout)
        self.assertEqual(report["experiments_per_budget"], 32.0)
        self.assertEqual(report["rounds_R"], 8.0)
        self.assertFalse(report["judgments"]["A_total_loops"]["pass"])
        self.assertEqual(completed.returncode, 1)

    def test_normal_budget_cannot_silently_exceed_two_days(self) -> None:
        completed = self.project(
            "--work-seconds", "0", "--agent-timeout", "176400",
        )
        report = json.loads(completed.stdout)
        self.assertEqual(report["rounds_R"], 49.0)
        self.assertFalse(report["judgments"]["budget_limit"]["pass"])
        self.assertEqual(completed.returncode, 1)

    def test_confirmed_exception_preserves_actual_budget_and_failed_reference_checks(self) -> None:
        completed = self.project(
            "--work-seconds", "18000", "--agent-timeout", "259200", "--over-budget",
        )
        report = json.loads(completed.stdout)
        self.assertEqual(report["rounds_24h"], 4.0)
        self.assertEqual(report["rounds_R"], 12.0)
        for name in ("A_iteration_budget", "budget_limit"):
            self.assertFalse(report["judgments"][name]["pass"])
            self.assertTrue(report["judgments"][name]["excepted"])
        self.assertTrue(report["judgments"]["A_total_loops"]["pass"])
        self.assertTrue(report["over_budget"])
        self.assertEqual(completed.returncode, 0)

    def test_exception_does_not_waive_total_loops_or_judge_checks(self) -> None:
        for extra, status in (
            (["--agent-timeout", "172800"], "repair_required"),
            (["--verifier-timeout", "1800"], "repair_required"),
            (["--baseline", "0.9", "--score-max", "1"], "repair_required"),
            (["--score-max", "1"], "pending"),
        ):
            with self.subTest(extra=extra):
                completed = self.project(
                    "--work-seconds", "18000", "--agent-timeout", "259200",
                    "--over-budget", *extra,
                )
                report = json.loads(completed.stdout)
                self.assertEqual(report["status"], status)
                self.assertFalse(report["overall"])
                self.assertEqual(completed.returncode, 1)

    def test_exception_is_visible_in_text_not_reported_as_reference_pass(self) -> None:
        completed = self.project(
            "--work-seconds", "18000", "--agent-timeout", "259200",
            "--over-budget", json_output=False,
        )
        self.assertEqual(completed.returncode, 0)
        self.assertIn("A_iteration_budget: EXCEPTION", completed.stdout)
        self.assertIn("budget_limit: EXCEPTION", completed.stdout)

    def test_disjoint_gpus_do_not_double_available_rounds(self) -> None:
        for allocation in ([], ["--disjoint"]):
            with self.subTest(allocation=allocation):
                completed = self.project(
                    "--work-gpus", "1", "--judge-gpus", "1", *allocation,
                )
                report = json.loads(completed.stdout)
                self.assertEqual(report["rounds_R"], 5.0)
                self.assertEqual(report["cycle"], "2.00 h")
                self.assertFalse(report["judgments"]["A_iteration_budget"]["pass"])
                self.assertEqual(completed.returncode, 1)

    def test_cpu_judge_still_counts_work_time(self) -> None:
        completed = self.project("--work-gpus", "1", "--judge-gpus", "0")
        self.assertEqual(json.loads(completed.stdout)["rounds_R"], 5.0)
        self.assertEqual(completed.returncode, 1)

    def test_zero_work_cost_can_pass_without_a_bounded_metric(self) -> None:
        completed = self.project("--work-seconds", "0")
        report = json.loads(completed.stdout)
        self.assertEqual(report["rounds_R"], 10.0)
        self.assertIsNone(report["judgments"]["B_headroom"]["pass"])
        self.assertTrue(report["overall"])
        self.assertEqual(report.get("status"), "pass")
        self.assertEqual(completed.returncode, 0)

    def test_bounded_headroom_includes_exact_threshold_but_not_real_shortfall(self) -> None:
        for baseline, ceiling, passes in (
            ("0.8", "1", True),
            ("80", "100", True),
            ("0.79", "1", True),
            ("0.800000001", "1", False),
        ):
            with self.subTest(baseline=baseline, ceiling=ceiling):
                completed = self.project(
                    "--work-seconds", "0", "--baseline", baseline, "--score-max", ceiling,
                )
                report = json.loads(completed.stdout)
                self.assertIs(report["judgments"]["B_headroom"]["pass"], passes)
                self.assertIs(report["overall"], passes)
                self.assertEqual(report.get("status"), "pass" if passes else "repair_required")
                self.assertEqual(completed.returncode, 0 if passes else 1)

    def test_missing_bounded_baseline_is_pending_unless_another_check_fails(self) -> None:
        for extra, expected_status, rounds in (
            (["--work-seconds", "0"], "pending", 10.0),
            ([], "repair_required", 5.0),
            (["--work-seconds", "0", "--verifier-timeout", "1800"], "repair_required", 10.0),
        ):
            with self.subTest(extra=extra):
                completed = self.project("--score-max", "1", *extra)
                report = json.loads(completed.stdout)
                self.assertIsNone(report["judgments"]["B_headroom"]["pass"])
                self.assertEqual(report["J_seconds"], 3600)
                self.assertEqual(report["rounds_R"], rounds)
                self.assertFalse(report["overall"])
                self.assertEqual(report.get("status"), expected_status)
                self.assertEqual(completed.returncode, 1)

    def test_pending_text_does_not_claim_repair_or_skip(self) -> None:
        completed = self.project(
            "--work-seconds", "0", "--score-max", "1", json_output=False,
        )
        self.assertEqual(completed.returncode, 1)
        self.assertIn("B_headroom: PENDING", completed.stdout)
        self.assertIn("overall: PENDING", completed.stdout)
        self.assertNotIn("REPAIR REQUIRED", completed.stdout)
        self.assertNotIn("skip", completed.stdout)

    def test_invalid_numeric_inputs_are_argument_errors(self) -> None:
        cases = [
            (flag, value)
            for flag in (
                "--unit-seconds", "--full-units", "--overhead-seconds", "--work-seconds",
                "--agent-timeout", "--verifier-timeout", "--score-max", "--baseline",
            )
            for value in ("nan", "inf", "-inf")
        ] + [
            ("--unit-seconds", "-1"), ("--overhead-seconds", "-1"),
            ("--work-seconds", "-1"), ("--full-units", "0"),
            ("--agent-timeout", "0"), ("--verifier-timeout", "-1"),
            ("--work-gpus", "-1"), ("--judge-gpus", "-1"),
            ("--candidates-per-round", "0"), ("--score-max", "0"),
        ]
        for flag, value in cases:
            with self.subTest(flag=flag, value=value):
                completed = self.project(f"{flag}={value}")
                self.assertEqual(completed.returncode, 2)
                self.assertIn("error:", completed.stderr)
                self.assertIn(flag, completed.stderr)
                self.assertNotIn("Traceback", completed.stderr)
                self.assertEqual(completed.stdout, "")

    def test_degenerate_or_nonfinite_projections_do_not_emit_invalid_json(self) -> None:
        for extra in (
            ["--unit-seconds", "0", "--work-seconds", "0"],
            ["--unit-seconds", "1e308", "--full-units", "1e308"],
            ["--unit-seconds", "1e308", "--overhead-seconds", "1e308"],
            ["--unit-seconds", "1e308", "--work-seconds", "1e308"],
            ["--unit-seconds", "5e-324", "--work-seconds", "0"],
            ["--unit-seconds", "1e-300", "--work-seconds", "0", "--candidates-per-round", "100000"],
            ["--candidates-per-round", "1" + "0" * 309],
            ["--baseline=-1e308", "--score-max", "1e-308"],
        ):
            with self.subTest(extra=extra):
                completed = self.project(*extra)
                self.assertEqual(completed.returncode, 2)
                self.assertIn("error:", completed.stderr)
                self.assertNotIn("Traceback", completed.stderr)
                self.assertEqual(completed.stdout, "")


if __name__ == "__main__":
    unittest.main()
