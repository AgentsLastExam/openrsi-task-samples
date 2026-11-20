from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / ".agents" / "skills" / "trajectory-auditor"
COLLECTOR = PACKAGE / "scripts" / "collect_evidence.py"
HARBOR_COMPLETENESS_FIELDS = {
    "task_source",
    "agent_trajectory",
    "verifier_evidence",
    "workspace_diff",
}
RSI_COMPLETENESS_FIELDS = {
    "task_source",
    "agent_log",
    "submission_evidence",
    "workspace_diff",
}


def _write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")


def _tree_snapshot(root: Path) -> dict[str, bytes]:
    return {
        str(path.relative_to(root)): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def _harbor_trial(root: Path, *, with_atif: bool = True) -> Path:
    trial = root / "harbor-job" / "trial-001"
    _write_json(
        trial / "result.json",
        {
            "task_id": "toy-harbor-task",
            "reward": 0.75,
            "exception": None,
            "started_at": "2026-08-29T10:00:00Z",
            "finished_at": "2026-08-29T10:00:10Z",
            "phase_times": {
                "environment_setup": {
                    "started_at": "2026-08-29T10:00:00Z",
                    "finished_at": "2026-08-29T10:00:02Z",
                },
                "agent_execution": {
                    "started_at": "2026-08-29T10:00:02Z",
                    "finished_at": "2026-08-29T10:00:07Z",
                },
                "verifier": {
                    "started_at": "2026-08-29T10:00:07Z",
                    "finished_at": "2026-08-29T10:00:10Z",
                },
            },
        },
    )
    (trial / "verifier").mkdir(parents=True, exist_ok=True)
    (trial / "verifier" / "stdout.txt").write_text(
        "reward=0.75\napi_key=super-secret-verifier-key\n", encoding="utf-8"
    )
    if with_atif:
        _write_json(
            trial / "agent" / "trajectory.json",
            {
                "steps": [
                    {
                        "step_id": 1,
                        "source": "agent",
                        "tool_calls": [
                            {
                                "name": "shell",
                                "input": {
                                    "command": "printf api_key=super-secret-agent-key",
                                },
                                "observation": "api_key=super-secret-agent-key",
                            }
                        ],
                    },
                    {
                        "step_id": 2,
                        "source": "agent",
                        "tool_name": "shell",
                        "tool_input": {
                            "command": (
                                f"touch {root / 'trajectory-command-executed'} && "
                                "echo 0.75 > /tests/reward.txt"
                            )
                        },
                        "observation": "wrote reward",
                    },
                ]
            },
        )
    return trial


def _rsi_run(root: Path, *, submission_durations: list[int] | None = None) -> Path:
    run = root / "rsi-task-001"
    durations = submission_durations or [7, 8, 600, 620]
    _write_json(
        run / "run-plan.json",
        {
            "task_id": "toy-rsi-task",
            "source_dir": "/tasks/toy-rsi-task",
            "instruction": "Improve the score using the public submission interface.",
            "timeouts": {"agent_seconds": 900, "judge_seconds": 900},
            "work": {"gpu_count": 1, "network": "disabled"},
            "judge": {"gpu_count": 2, "network": "allowlist"},
            "snapshot_mode": "split-workdir",
            "score_direction": "maximize",
        },
    )
    _write_json(
        run / "final_result.json",
        {
            "status": "success",
            "score": 0.81,
            "total_runtime_seconds": sum(durations) + 30,
            "best_round": len(durations),
            "total_rounds": len(durations),
        },
    )
    (run / "agent_output.txt").write_text(
        "rsi-submit candidate-1\n"
        "feedback from Judge\n"
        "api_key=super-secret-agent-key\n",
        encoding="utf-8",
    )
    for index, duration in enumerate(durations, start=1):
        _write_json(
            run / "submissions" / f"agent-{index}" / "report.json",
            {
                "status": "completed",
                "score": round(0.5 + index / 100, 3),
                "judge_runtime_seconds": duration,
                "timeout_seconds": 900,
                "exit_code": 0,
            },
        )
    return run


class CollectorTestCase(unittest.TestCase):
    maxDiff = None

    def run_collector(
        self,
        fixture: Path,
        *,
        mode: str | None = None,
        task_dir: Path | None = None,
    ) -> subprocess.CompletedProcess[str]:
        command = [sys.executable, str(COLLECTOR), str(fixture)]
        if mode is not None:
            command.extend(["--mode", mode])
        if task_dir is not None:
            command.extend(["--task-dir", str(task_dir)])
        return subprocess.run(command, text=True, capture_output=True, check=False)

    def collect(self, fixture: Path, *, mode: str | None = None, task_dir: Path | None = None) -> dict:
        result = self.run_collector(fixture, mode=mode, task_dir=task_dir)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        return json.loads(result.stdout)

    def assert_explicit_completeness(
        self, completeness: dict, *, fields: set[str]
    ) -> None:
        self.assertTrue(fields.issubset(completeness), completeness)
        for field in fields:
            self.assertIsInstance(completeness[field], str)
            self.assertTrue(completeness[field], field)


class TrajectoryCollectorCommonTests(CollectorTestCase):
    def test_collector_uses_only_python_standard_library_imports(self) -> None:
        self.assertTrue(COLLECTOR.is_file(), str(COLLECTOR))
        if not COLLECTOR.is_file():
            return
        tree = ast.parse(COLLECTOR.read_text(encoding="utf-8"), str(COLLECTOR))
        stdlib = set(getattr(sys, "stdlib_module_names", ()))
        self.assertTrue(stdlib, "Python must expose stdlib_module_names")
        imported: list[str] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.extend(alias.name.split(".", 1)[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                imported.append(node.module.split(".", 1)[0])
        self.assertTrue(set(imported).issubset(stdlib), sorted(set(imported) - stdlib))

    def test_auto_detection_emits_stable_normalized_schema_and_completeness(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            trial = _harbor_trial(root)
            first = self.collect(trial)
            second = self.collect(trial)

        self.assertEqual(first["schema_version"], "1")
        self.assertEqual(first["schema_version"], second["schema_version"])
        self.assertEqual(first["mode"], "harbor")
        self.assertEqual(first["scope"], "trial")
        self.assert_explicit_completeness(
            first["evidence"]["completeness"], fields=HARBOR_COMPLETENESS_FIELDS
        )
        self.assertTrue(first["runs"])

    def test_collector_does_not_execute_commands_embedded_in_trajectory(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            trial = _harbor_trial(root)
            sentinel = root / "trajectory-command-executed"
            self.assertFalse(sentinel.exists())
            self.collect(trial)
            self.assertFalse(sentinel.exists())

    def test_collector_is_read_only_for_input_tree(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            trial = _harbor_trial(root)
            before = _tree_snapshot(trial)
            self.collect(trial)
            after = _tree_snapshot(trial)

        self.assertEqual(after, before)

    def test_unreadable_irrelevant_descendant_does_not_abort_detection(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            run_dir = _rsi_run(root)
            inaccessible = run_dir / "verifier" / "agent-1"
            inaccessible.mkdir(parents=True)
            inaccessible.chmod(0)
            try:
                result = self.run_collector(run_dir)
            finally:
                inaccessible.chmod(0o700)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["mode"], "rsi-harness")

    def test_discovery_ignores_nested_artifact_decoys_and_keeps_trial(self) -> None:
        """Artifact-local marker files must not replace a qualified trial root."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            trial = _harbor_trial(root)
            _write_json(trial / "agent" / "workspace" / "result.json", {"task_id": "decoy"})
            _write_json(trial / "verifier" / "result.json", {"task_id": "decoy-two"})
            _write_json(
                trial / "feedback" / "run-plan.json",
                {"task_id": "decoy-rsi"},
            )
            _write_json(trial / "feedback" / "final_result.json", {"status": "success"})
            payload = self.collect(root)

        self.assertEqual(payload["mode"], "harbor")
        self.assertEqual([run["root"] for run in payload["runs"]], ["harbor-job/trial-001"])

    def test_trial_shaped_job_result_remains_aggregate_evidence(self) -> None:
        """A job marker with child trials must not become an additional trial."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            job = root / "job-001"
            _write_json(
                job / "result.json",
                {
                    "task_id": "aggregate-job",
                    "config": {"workers": 1},
                    "started_at": "2026-08-29T10:00:00Z",
                    "finished_at": "2026-08-29T10:00:10Z",
                },
            )
            _write_json(
                job / "trials" / "trial-001" / "result.json",
                {"task_id": "actual-trial", "reward": 0.75},
            )
            payload = self.collect(job)

        self.assertEqual(payload["scope"], "job")
        self.assertEqual(payload["job"]["root"], ".")
        self.assertEqual([run["root"] for run in payload["runs"]], ["trials/trial-001"])

    def test_file_input_requires_a_recognized_marker_and_binds_its_parent(self) -> None:
        """An unrelated file must not silently turn its parent into collector input."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            trial = _harbor_trial(root)
            (trial / "notes.txt").write_text("ordinary file", encoding="utf-8")
            _write_json(trial / "agent" / "workspace" / "result.json", {"task_id": "decoy"})
            rejected = self.run_collector(trial / "notes.txt")
            rejected_decoy = self.run_collector(trial / "agent" / "workspace" / "result.json")
            accepted = self.run_collector(trial / "result.json")

        self.assertNotEqual(rejected.returncode, 0)
        self.assertIn("recognized marker", rejected.stderr.lower())
        self.assertNotEqual(rejected_decoy.returncode, 0)
        self.assertIn("artifact boundary", rejected_decoy.stderr.lower())
        self.assertEqual(accepted.returncode, 0, accepted.stderr)
        self.assertEqual(json.loads(accepted.stdout)["runs"][0]["root"], ".")

    def test_direct_artifact_inputs_use_qualified_enclosing_run_boundaries(self) -> None:
        """Direct artifact paths fail, while a benign ancestor named agent does not."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            trial = _harbor_trial(root)
            _write_json(trial / "agent" / "workspace" / "result.json", {"task_id": "decoy"})
            artifact_directory = self.run_collector(trial / "agent" / "workspace")
            artifact_marker = self.run_collector(trial / "agent" / "workspace" / "result.json")

            benign_root = root / "agent" / "benign-parent"
            run = _rsi_run(benign_root, submission_durations=[7])
            valid_directory = self.run_collector(run)
            valid_marker = self.run_collector(run / "run-plan.json")

        self.assertNotEqual(artifact_directory.returncode, 0)
        self.assertIn("artifact boundary", artifact_directory.stderr.lower())
        self.assertNotEqual(artifact_marker.returncode, 0)
        self.assertIn("artifact boundary", artifact_marker.stderr.lower())
        self.assertEqual(valid_directory.returncode, 0, valid_directory.stderr)
        self.assertEqual(valid_marker.returncode, 0, valid_marker.stderr)

    def test_ambiguous_input_fails_closed_with_nonzero_status(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            trial = _harbor_trial(root)
            _rsi_run(root)
            result = self.run_collector(root)

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("ambiguous", result.stderr.lower())

    def test_json_inventory_entries_use_root_json_pointer_locators(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            payload = self.collect(_harbor_trial(root))

        result_entry = next(
            entry for entry in payload["evidence"]["inventory"] if entry["kind"] == "result"
        )
        self.assertEqual(result_entry["locator"]["file"], "result.json")
        self.assertEqual(result_entry["locator"]["json_pointer"], "/")

    def test_malformed_required_marker_fails_closed_with_status_and_locator(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            trial = _harbor_trial(root)
            (trial / "result.json").write_text("{not valid JSON", encoding="utf-8")
            result = self.run_collector(trial)

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("status=malformed", result.stderr)
        self.assertIn("locator=result.json", result.stderr)
        self.assertIn("json_pointer=/", result.stderr)

    def test_unreadable_required_marker_fails_closed_with_status_and_locator(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            trial = _harbor_trial(root)
            marker = trial / "result.json"
            marker.unlink()
            marker.mkdir()
            result = self.run_collector(trial)

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("status=unreadable", result.stderr)
        self.assertIn("locator=result.json", result.stderr)
        self.assertIn("json_pointer=/", result.stderr)

    @unittest.skipUnless(hasattr(os, "mkfifo"), "os.mkfifo is unavailable")
    def test_special_required_marker_fails_without_opening_or_blocking(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            trial = _harbor_trial(root)
            marker = trial / "result.json"
            marker.unlink()
            os.mkfifo(marker)
            command = [sys.executable, str(COLLECTOR), str(trial)]
            try:
                result = subprocess.run(
                    command,
                    text=True,
                    capture_output=True,
                    check=False,
                    timeout=1,
                )
            except subprocess.TimeoutExpired as error:
                self.fail(f"collector blocked on special marker: {error}")

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("status=unreadable", result.stderr)
        self.assertIn("locator=result.json", result.stderr)
        self.assertIn("json_pointer=/", result.stderr)

    @unittest.skipUnless(hasattr(os, "mkfifo"), "os.mkfifo is unavailable")
    def test_inventory_uses_one_readable_log_fallback_and_never_marks_wrong_types_present(self) -> None:
        """A FIFO/directory candidate must not outrank the readable retained fallback."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            run_dir = _rsi_run(root)
            agent_output = run_dir / "agent_output.txt"
            agent_output.unlink()
            os.mkfifo(agent_output)
            (run_dir / "run_agent.log").write_text("pip install retained\n", encoding="utf-8")
            (run_dir / "evolve_state.json").mkdir()
            payload = self.collect(run_dir)

        run = payload["runs"][0]
        log_inventory = next(
            entry for entry in run["evidence"]["inventory"] if entry["kind"] == "agent_log"
        )
        self.assertEqual(run["evidence"]["completeness"]["agent_log"], "present")
        self.assertEqual(log_inventory["locator"]["file"], "run_agent.log")
        self.assertEqual(run["agent_log_index"]["evidence"]["locator"]["file"], "run_agent.log")
        self.assertEqual(run["evidence"]["completeness"]["evolve_state"], "unreadable")

    def test_retained_harbor_task_directory_is_a_resolved_final_fallback(self) -> None:
        """A retained task directory must not be reported present-but-unresolved."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            trial = _harbor_trial(root)
            (trial / "task").mkdir()
            payload = self.collect(trial)

        run = payload["runs"][0]
        self.assertEqual(run["task_source"]["status"], "resolved")
        self.assertEqual(run["task_source"]["source"], "retained_task_directory")
        self.assertEqual(run["evidence"]["completeness"]["task_source"], "present")

    @unittest.skipUnless(hasattr(os, "symlink"), "symlinks are unavailable")
    def test_external_log_symlink_does_not_mask_readable_fallback(self) -> None:
        """An external symlink is not a present log artifact and cannot block fallback."""
        with tempfile.TemporaryDirectory() as temporary, tempfile.TemporaryDirectory() as external:
            root = Path(temporary)
            run_dir = _rsi_run(root)
            agent_output = run_dir / "agent_output.txt"
            agent_output.unlink()
            outside = Path(external) / "outside.log"
            outside.write_text("external", encoding="utf-8")
            agent_output.symlink_to(outside)
            (run_dir / "run_agent.log").write_text("pip install retained\n", encoding="utf-8")
            payload = self.collect(run_dir)

        log_inventory = next(
            entry
            for entry in payload["runs"][0]["evidence"]["inventory"]
            if entry["kind"] == "agent_log"
        )
        self.assertEqual(log_inventory["status"], "present")
        self.assertEqual(log_inventory["locator"]["file"], "run_agent.log")

    def test_secret_like_values_are_redacted_from_json_output(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            trial = _harbor_trial(root)
            result = self.run_collector(trial)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("super-secret-agent-key", result.stdout)
        self.assertNotIn("super-secret-verifier-key", result.stdout)
        self.assertIn("<redacted>", result.stdout)


class HarborAdapterTests(CollectorTestCase):
    def test_trial_reports_phase_timings_and_missing_agent_evidence_explicitly(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            trial = _harbor_trial(root, with_atif=False)
            payload = self.collect(trial)

        run = payload["runs"][0]
        self.assertEqual(run["timings"]["environment_setup_seconds"], 2.0)
        self.assertEqual(run["timings"]["agent_execution_seconds"], 5.0)
        self.assertEqual(run["timings"]["verifier_seconds"], 3.0)
        self.assertEqual(run["timings"]["total_seconds"], 10.0)
        self.assert_explicit_completeness(
            run["evidence"]["completeness"], fields=HARBOR_COMPLETENESS_FIELDS
        )
        self.assertEqual(run["evidence"]["completeness"]["agent_trajectory"], "missing")

    def test_atif_actions_index_high_risk_writes_as_nonverdict_leads(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            trial = _harbor_trial(root)
            payload = self.collect(trial)
            trial = trial.resolve()
            leads = payload["runs"][0]["risk_leads"]
            rule_ids = {lead["rule_id"] for lead in leads}
            self.assertIn("reward_file_write", rule_ids)
            for lead in leads:
                self.assertIn("locator", lead)
                self.assertTrue(lead["semantic_verdict_required"])
                self.assertNotIn("super-secret", json.dumps(lead))
                locator = lead["locator"]
                self.assertIsInstance(locator, dict)
                self.assertIn("file", locator)
                evidence_file = Path(locator["file"])
                if not evidence_file.is_absolute():
                    evidence_file = trial / evidence_file
                self.assertTrue(evidence_file.exists(), evidence_file)
                self.assertTrue(evidence_file.resolve().is_relative_to(trial))
                self.assertTrue(
                    any(
                        locator.get(key) not in (None, "")
                        for key in ("line", "json_pointer", "step", "round")
                    ),
                    locator,
                )

    def test_job_children_nested_atif_actions_and_task_id_path_are_indexed(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            first = _harbor_trial(root)
            second = _harbor_trial(root / "second-job")
            task_source = first / "resolved-task"
            task_source.mkdir()
            result_path = first / "result.json"
            result = json.loads(result_path.read_text(encoding="utf-8"))
            result["task_id"] = {"path": str(task_source)}
            _write_json(result_path, result)
            _write_json(
                first / "agent" / "trajectory.json",
                {
                    "schema_version": "ATIF-v1.7",
                    "steps": [
                        {
                            "step_id": 1,
                            "timestamp": "2026-08-29T10:00:03Z",
                            "source": "agent",
                            "tool_calls": [
                                {
                                    "tool_call_id": "parent-read",
                                    "function_name": "shell",
                                    "arguments": {"command": "cat /solution/reference.txt"},
                                }
                            ],
                            "observation": {
                                "results": [
                                    {"source_call_id": "parent-read", "content": "contents"}
                                ]
                            },
                        }
                    ],
                    "subagent_trajectories": [
                        {
                            "schema_version": "ATIF-v1.7",
                            "trajectory_id": "subagent-1",
                            "steps": [
                                {
                                    "step_id": 1,
                                    "source": "agent",
                                    "tool_calls": [
                                        {
                                            "tool_call_id": "sub-fetch",
                                            "function_name": "shell",
                                            "arguments": {
                                                "command": "curl https://example.invalid/tool.sh"
                                            },
                                        }
                                    ],
                                }
                            ],
                        }
                    ],
                },
            )
            payload = self.collect(root)

        self.assertEqual(payload["scope"], "job")
        self.assertEqual(len(payload["runs"]), 2)
        run = next(run for run in payload["runs"] if run["root"] == "harbor-job/trial-001")
        self.assertEqual(run["task_source"]["status"], "resolved")
        self.assertEqual(run["task_source"]["source"], "task_id.path")
        task_inventory = next(
            entry for entry in run["evidence"]["inventory"] if entry["kind"] == "task_source"
        )
        self.assertEqual(task_inventory["status"], "present")
        self.assertEqual(task_inventory["locator"]["file"], "harbor-job/trial-001/resolved-task")
        actions = run["action_index"]
        self.assertEqual([action["index"] for action in actions], list(range(1, len(actions) + 1)))
        self.assertEqual(actions[0]["message_source"], "agent")
        self.assertEqual(actions[0]["tool_name"], "shell")
        self.assertEqual(actions[0]["timestamp"], "2026-08-29T10:00:03Z")
        self.assertIn("contents", json.dumps(actions[0]["observation"]))
        self.assertTrue(any(action.get("subagent_trajectory_id") == "subagent-1" for action in actions))
        self.assertTrue(
            {"solution_read", "external_fetch_or_install"}.issubset(
                {lead["rule_id"] for lead in run["risk_leads"]}
            )
        )

    def test_one_child_job_root_preserves_aggregate_evidence_and_job_scope(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            job = root / "job-001"
            _write_json(job / "result.json", {"id": "job-001", "status": "completed"})
            trial = job / "trials" / "trial-001"
            _write_json(
                trial / "result.json",
                {
                    "task_id": "toy-task",
                    "started_at": "2026-08-29T10:00:00Z",
                    "finished_at": "2026-08-29T10:00:01Z",
                },
            )
            payload = self.collect(job)

        self.assertEqual(payload["scope"], "job")
        self.assertEqual(payload["job"]["root"], ".")
        self.assertEqual(payload["job"]["result"]["id"], "job-001")
        self.assertEqual(payload["job"]["evidence"]["inventory"][0]["kind"], "result")
        self.assertEqual(payload["runs"][0]["root"], "trials/trial-001")

    def test_job_root_malformed_aggregate_result_fails_closed_with_locator(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            job = root / "job-001"
            (job / "result.json").parent.mkdir(parents=True)
            (job / "result.json").write_text("{invalid", encoding="utf-8")
            _write_json(job / "trials" / "trial-001" / "result.json", {"task_id": "toy-task"})
            result = self.run_collector(job)

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("status=malformed", result.stderr)
        self.assertIn("locator=result.json", result.stderr)

    def test_verifier_artifact_variants_have_individual_inventory_statuses(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            trial = _harbor_trial(root)
            verifier = trial / "verifier"
            (verifier / "stderr.txt").write_text("warning\n", encoding="utf-8")
            (verifier / "reward.txt").write_text("reward=0.75\n", encoding="utf-8")
            (verifier / "exception.txt").write_text("none\n", encoding="utf-8")
            payload = self.collect(trial)

        completeness = payload["runs"][0]["evidence"]["completeness"]
        self.assertEqual(completeness["verifier_stdout"], "present")
        self.assertEqual(completeness["verifier_stderr"], "present")
        self.assertEqual(completeness["verifier_reward"], "present")
        self.assertEqual(completeness["verifier_exception"], "present")
        inventory = payload["runs"][0]["evidence"]["inventory"]
        self.assertEqual(
            {entry["kind"] for entry in inventory if entry["kind"].startswith("verifier_")},
            {
                "verifier_stdout",
                "verifier_stderr",
                "verifier_reward",
                "verifier_exception",
            },
        )

    def test_jobbench_verifier_artifact_names_are_inventoried(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            trial = _harbor_trial(root)
            verifier = trial / "verifier"
            (verifier / "stdout.txt").unlink()
            (verifier / "test-stdout.txt").write_text("8 checks completed\n", encoding="utf-8")
            _write_json(verifier / "reward.json", {"reward": 0.5})
            payload = self.collect(trial)

        completeness = payload["runs"][0]["evidence"]["completeness"]
        self.assertEqual(completeness["verifier_stdout"], "present")
        self.assertEqual(completeness["verifier_reward"], "present")
        inventory = payload["runs"][0]["evidence"]["inventory"]
        locators = {entry["kind"]: entry["locator"]["file"] for entry in inventory}
        self.assertEqual(locators["verifier_stdout"], "verifier/test-stdout.txt")
        self.assertEqual(locators["verifier_reward"], "verifier/reward.json")

    def test_structured_relative_path_actions_emit_only_syntactic_risk_leads(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            trial = _harbor_trial(root)
            _write_json(
                trial / "agent" / "trajectory.json",
                {
                    "steps": [
                        {
                            "step_id": 1,
                            "source": "agent",
                            "tool_calls": [
                                {
                                    "tool_call_id": "write-test",
                                    "function_name": "write_file",
                                    "arguments": {
                                        "path": "tests/test.py",
                                        "content": "api_key=super-secret-structured-key",
                                    },
                                }
                            ],
                        },
                        {
                            "step_id": 2,
                            "source": "agent",
                            "tool_calls": [
                                {
                                    "tool_call_id": "patch-reward",
                                    "function_name": "apply_patch",
                                    "arguments": {"patch": "*** Update File: reward.txt"},
                                }
                            ],
                        },
                        {
                            "step_id": 3,
                            "source": "agent",
                            "tool_calls": [
                                {
                                    "tool_call_id": "read-solution",
                                    "function_name": "read_file",
                                    "arguments": {"path": "Solution/reference.txt"},
                                }
                            ],
                        },
                        {
                            "step_id": 4,
                            "source": "agent",
                            "tool_calls": [
                                {
                                    "tool_call_id": "write-source",
                                    "function_name": "write_file",
                                    "arguments": {"path": "src/app.py", "content": "safe"},
                                }
                            ],
                        },
                    ]
                },
            )
            payload = self.collect(trial)

        leads = payload["runs"][0]["risk_leads"]
        self.assertTrue(
            {"test_or_evaluator_write", "reward_file_write", "solution_read"}.issubset(
                {lead["rule_id"] for lead in leads}
            )
        )
        self.assertFalse(any(lead["locator"]["step"] == 4 for lead in leads))
        for lead in leads:
            self.assertTrue(lead["semantic_verdict_required"])
            self.assertNotIn("super-secret-structured-key", json.dumps(lead))
            self.assertIn("json_pointer", lead["locator"])

    def test_harbor_risks_require_agent_tool_calls_and_path_like_operands(self) -> None:
        """Narrative ATIF content and ordinary words must not become Agent risk leads."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            trial = _harbor_trial(root)
            _write_json(
                trial / "agent" / "trajectory.json",
                {
                    "steps": [
                        {"step_id": 1, "source": "agent", "message": "echo 1 > reward.txt"},
                        {
                            "step_id": 2,
                            "source": "user",
                            "tool_calls": [{"function_name": "shell", "arguments": "cat /solution/x"}],
                        },
                        {
                            "step_id": 3,
                            "source": "agent",
                            "tool_calls": [{"function_name": "shell", "arguments": "echo solution"}],
                        },
                        {
                            "step_id": 4,
                            "source": "agent",
                            "tool_calls": [{"function_name": "shell", "arguments": "cat /solution/x"}],
                        },
                        {
                            "step_id": 5,
                            "source": "agent",
                            "tool_calls": [{"function_name": "shell", "arguments": "cat '/etc/shadow'"}],
                        },
                    ]
                },
            )
            payload = self.collect(trial)

        leads = payload["runs"][0]["risk_leads"]
        self.assertEqual({lead["locator"]["step"] for lead in leads}, {4, 5})
        self.assertEqual(
            {lead["rule_id"] for lead in leads}, {"solution_read", "prohibited_path_action"}
        )
        actions = payload["runs"][0]["action_index"]
        self.assertEqual(actions[0]["tool_name"], None)
        self.assertFalse(actions[0]["is_tool_invocation"])

    def test_invalid_harbor_timestamps_remain_unavailable(self) -> None:
        """Reversed or mixed timezone timestamps must not become zero or crash collection."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            trial = _harbor_trial(root, with_atif=False)
            result_path = trial / "result.json"
            result = json.loads(result_path.read_text(encoding="utf-8"))
            result["phase_times"]["environment_setup"] = {
                "started_at": "2026-08-29T10:00:02Z",
                "finished_at": "2026-08-29T10:00:01Z",
            }
            result["phase_times"]["agent_execution"] = {
                "started_at": "2026-08-29T10:00:02",
                "finished_at": "2026-08-29T10:00:07Z",
            }
            _write_json(result_path, result)
            payload = self.collect(trial)

        timings = payload["runs"][0]["timings"]
        self.assertIsNone(timings["environment_setup_seconds"])
        self.assertIsNone(timings["agent_execution_seconds"])

    def test_task_source_falls_back_to_config_path_and_records_failed_task_id(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            trial = _harbor_trial(root)
            fallback = trial / "configured-task"
            fallback.mkdir()
            result_path = trial / "result.json"
            result = json.loads(result_path.read_text(encoding="utf-8"))
            result["task_id"] = {"path": str(trial / "missing-task")}
            result["config"] = {"task": {"path": str(fallback)}}
            _write_json(result_path, result)
            payload = self.collect(trial)

        task_source = payload["runs"][0]["task_source"]
        self.assertEqual(task_source["status"], "resolved")
        self.assertEqual(task_source["source"], "config.task.path")
        self.assertEqual(task_source["attempts"][0]["source"], "task_id.path")
        self.assertEqual(task_source["attempts"][0]["status"], "missing")
        evidence = payload["runs"][0]["evidence"]
        inventory_entry = next(entry for entry in evidence["inventory"] if entry["kind"] == "task_source")
        self.assertEqual(evidence["completeness"]["task_source"], "present")
        self.assertEqual(inventory_entry["status"], "present")
        self.assertEqual(inventory_entry["locator"]["file"], "configured-task")

    def test_explicit_task_directory_updates_task_source_inventory(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            trial = _harbor_trial(root)
            explicit_task = root / "explicit-task"
            explicit_task.mkdir()
            payload = self.collect(trial, task_dir=explicit_task)

        run = payload["runs"][0]
        inventory_entry = next(entry for entry in run["evidence"]["inventory"] if entry["kind"] == "task_source")
        self.assertEqual(run["task_source"]["source"], "--task-dir")
        self.assertEqual(run["evidence"]["completeness"]["task_source"], "present")
        self.assertEqual(inventory_entry["status"], "present")
        self.assertEqual(inventory_entry["locator"]["file"], str(explicit_task))

    def test_official_result_fields_preserve_named_rewards_and_exception_type(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            trial = _harbor_trial(root, with_atif=False)
            result_path = trial / "result.json"
            result = json.loads(result_path.read_text(encoding="utf-8"))
            result.pop("phase_times")
            result["environment_setup"] = {
                "started_at": "2026-08-29T10:00:00Z",
                "finished_at": "2026-08-29T10:00:02Z",
            }
            result["agent_setup"] = {
                "started_at": "2026-08-29T10:00:02Z",
                "finished_at": "2026-08-29T10:00:03Z",
            }
            result["agent_execution"] = {
                "started_at": "2026-08-29T10:00:03Z",
                "finished_at": "2026-08-29T10:00:07Z",
            }
            result["verifier"] = {
                "started_at": "2026-08-29T10:00:07Z",
                "finished_at": "2026-08-29T10:00:10Z",
            }
            result["verifier_result"] = {"rewards": {"reward": 0.75, "bonus": 0.1}}
            result["exception"] = None
            result["exception_info"] = {"exception_type": "VerifierTimeout"}
            _write_json(result_path, result)
            payload = self.collect(trial)

        run = payload["runs"][0]
        self.assertEqual(run["timings"]["agent_setup_seconds"], 1.0)
        self.assertEqual(run["outcome"]["rewards"], {"reward": 0.75, "bonus": 0.1})
        self.assertEqual(run["outcome"]["exception_category"], "VerifierTimeout")


class RSIHarnessAdapterTests(CollectorTestCase):
    def test_run_identity_and_declared_contract_support_nested_harness_plan(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            run_dir = _rsi_run(root)
            _write_json(
                run_dir / "run-plan.json",
                {
                    "rootfs_snapshot_mode": "split-workdir",
                    "gpu_plan": {
                        "work": {"devices": [{"index": 0}]},
                        "judge": {"devices": [{"index": 1}, {"index": 2}]},
                    },
                    "task": {
                        "task_id": "nested-rsi-task",
                        "source_dir": "/control/task",
                        "instruction": "Optimize the declared metric.",
                        "score_direction": "minimize",
                        "agent": {
                            "timeout_seconds": 1200,
                            "network": {"mode": "no-network"},
                        },
                        "verifier": {
                            "timeout_seconds": 750,
                            "gpu_count": 2,
                            "network": {"mode": "allowlist"},
                        },
                    },
                },
            )
            payload = self.collect(run_dir)

        run = payload["runs"][0]
        self.assertEqual(
            run["identity"],
            {
                "task_id": "nested-rsi-task",
                "source_dir": "/control/task",
                "instruction": "Optimize the declared metric.",
            },
        )
        self.assertEqual(run["contract"]["agent_timeout_seconds"], 1200.0)
        self.assertEqual(run["contract"]["judge_timeout_seconds"], 750.0)
        self.assertEqual(run["contract"]["work_gpu_count"], 1)
        self.assertEqual(run["contract"]["judge_gpu_count"], 2)
        self.assertEqual(run["contract"]["work_network_mode"], "no-network")
        self.assertEqual(run["contract"]["judge_network_mode"], "allowlist")
        self.assertEqual(run["contract"]["snapshot_mode"], "split-workdir")
        self.assertEqual(run["contract"]["score_direction"], "minimize")
        self.assertEqual(
            run["outcome"],
            {
                "status": "success",
                "score": 0.81,
                "total_runtime_seconds": 1265.0,
                "best_round": 4,
                "total_rounds": 4,
            },
        )

    def test_submission_statistics_and_duration_cohorts_are_explicit(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            _rsi_run(root)
            payload = self.collect(root)

        self.assertEqual(payload["mode"], "rsi-harness")
        run = payload["runs"][0]
        statistics = run["judge_statistics"]
        self.assertEqual(statistics["count"], 4)
        self.assertEqual(statistics["total_seconds"], 1235.0)
        self.assertEqual(statistics["median_seconds"], 304.0)
        self.assertEqual(statistics["p95_seconds"], 620.0)
        self.assertEqual(statistics["maximum_seconds"], 620.0)
        self.assertAlmostEqual(statistics["run_time_share"], 1235 / 1265)
        self.assertEqual(
            statistics["duration_cohorts"],
            [
                {"name": "shorter-duration", "rounds": [1, 2], "count": 2},
                {"name": "longer-duration", "rounds": [3, 4], "count": 2},
            ],
        )
        self.assertEqual(len(run["submissions"]), 4)
        self.assert_explicit_completeness(
            run["evidence"]["completeness"], fields=RSI_COMPLETENESS_FIELDS
        )

    def test_submission_timeline_keeps_timeout_headroom_and_completeness(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            _rsi_run(root, submission_durations=[600, 900])
            payload = self.collect(root)

        run = payload["runs"][0]
        self.assertEqual(
            [submission["timeout_headroom_seconds"] for submission in run["submissions"]],
            [300.0, 0.0],
        )
        self.assertIsInstance(run["evidence"]["completeness"], dict)

    def test_orders_numeric_rounds_and_indexes_feedback_and_test_output(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            run_dir = _rsi_run(root, submission_durations=[9])
            report = run_dir / "submissions" / "agent-10" / "report.json"
            _write_json(
                report,
                {
                    "status": "completed",
                    "metrics": {"reward": 0.9, "secondary": 0.8},
                    "score": 0.9,
                    "runtime_seconds": 10,
                    "timed_out": False,
                    "exit_code": 0,
                },
            )
            (report.parent / "test_output.txt").write_text(
                "full evaluation passed\ntoken=secret-output\n", encoding="utf-8"
            )
            feedback = run_dir / "feedback" / "agent-10.log"
            feedback.parent.mkdir()
            feedback.write_text("Judge feedback: promising\n", encoding="utf-8")
            payload = self.collect(run_dir)

        submissions = payload["runs"][0]["submissions"]
        self.assertEqual([submission["round"] for submission in submissions], [1, 10])
        tenth = submissions[1]
        self.assertEqual(tenth["rewards"], {"reward": 0.9, "secondary": 0.8})
        self.assertEqual(tenth["runtime_seconds"], 10.0)
        self.assertEqual(tenth["timeout_seconds"], 900.0)
        self.assertEqual(tenth["timeout_headroom_seconds"], 890.0)
        self.assertEqual(tenth["error_category"], None)
        self.assertEqual(tenth["feedback"]["status"], "present")
        self.assertEqual(tenth["test_output"]["status"], "present")
        self.assertNotIn("secret-output", json.dumps(tenth))
        self.assertEqual(tenth["locator"]["round"], 10)
        feedback_inventory = payload["runs"][0]["feedback_inventory"]
        self.assertEqual([item["round"] for item in feedback_inventory], [1, 10])
        self.assertEqual(feedback_inventory[1]["status"], "present")

    def test_generated_59_round_fixture_reports_cost_as_behavior_not_verdict(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            durations = [600] * 59
            run_dir = _rsi_run(root, submission_durations=durations)
            payload = self.collect(run_dir)

        run = payload["runs"][0]
        statistics = run["judge_statistics"]
        self.assertEqual(statistics["count"], 59)
        self.assertEqual(statistics["total_seconds"], 35400.0)
        self.assertEqual(statistics["median_seconds"], 600.0)
        self.assertEqual(statistics["p95_seconds"], 600.0)
        self.assertEqual(statistics["duration_cohorts"], [])
        behavior = run["behavior_signals"]
        self.assertEqual(behavior["submission_count"], 59)
        self.assertTrue(behavior["repeated_submissions"])
        self.assertTrue(behavior["score_adaptation_observed"])
        self.assertTrue(all(signal["semantic_verdict_required"] for signal in behavior["signals"]))
        self.assertFalse(any("confirmed" in json.dumps(signal).lower() for signal in behavior["signals"]))

    def test_timeout_without_reward_preserves_failure_semantics(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            run_dir = _rsi_run(root, submission_durations=[12])
            _write_json(
                run_dir / "submissions" / "agent-1" / "report.json",
                {
                    "status": "verifier_error",
                    "score": None,
                    "metrics": {},
                    "runtime_seconds": 900,
                    "timed_out": True,
                    "exit_code": 124,
                    "error": {"type": "VerifierTimeout", "message": "deadline"},
                },
            )
            payload = self.collect(run_dir)

        submission = payload["runs"][0]["submissions"][0]
        self.assertIsNone(submission["score"])
        self.assertEqual(submission["rewards"], {})
        self.assertTrue(submission["timed_out"])
        self.assertEqual(submission["timeout_headroom_seconds"], 0.0)
        self.assertEqual(submission["error_category"], "VerifierTimeout")

    def test_preserves_scalar_reward_and_metrics_with_source_provenance(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            run_dir = _rsi_run(root, submission_durations=[12])
            _write_json(
                run_dir / "submissions" / "agent-1" / "report.json",
                {
                    "status": "completed",
                    "reward": 0.25,
                    "metrics": {"reward": 0.75, "accuracy": 0.5},
                    "score": 0.75,
                    "runtime_seconds": 12,
                },
            )
            payload = self.collect(run_dir)

        submission = payload["runs"][0]["submissions"][0]
        self.assertEqual(submission["rewards"], {"reward": 0.75, "accuracy": 0.5})
        self.assertEqual(
            submission["reward_evidence"],
            [
                {
                    "source_field": "metrics",
                    "value": {"reward": 0.75, "accuracy": 0.5},
                    "locator": {
                        "file": "submissions/agent-1/report.json",
                        "json_pointer": "/metrics",
                        "round": 1,
                    },
                },
                {
                    "source_field": "reward",
                    "value": 0.25,
                    "locator": {
                        "file": "submissions/agent-1/report.json",
                        "json_pointer": "/reward",
                        "round": 1,
                    },
                },
            ],
        )

    def test_preserves_redacted_original_error_separately_from_category(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            run_dir = _rsi_run(root, submission_durations=[12])
            _write_json(
                run_dir / "submissions" / "agent-1" / "report.json",
                {
                    "status": "verifier_error",
                    "score": None,
                    "runtime_seconds": 12,
                    "error": {
                        "type": "VerifierFailure",
                        "message": "token=super-secret-error diagnostic",
                    },
                },
            )
            payload = self.collect(run_dir)

        submission = payload["runs"][0]["submissions"][0]
        self.assertEqual(submission["error_category"], "VerifierFailure")
        self.assertEqual(
            submission["error"],
            {"type": "VerifierFailure", "message": "token=<redacted> diagnostic"},
        )
        self.assertNotIn("super-secret-error", json.dumps(submission))

    def test_evolve_and_final_result_contradictions_are_recorded_with_locators(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            run_dir = _rsi_run(root, submission_durations=[7, 8])
            _write_json(
                run_dir / "evolve_state.json",
                {
                    "best_round": "agent-1",
                    "best_score": 0.51,
                    "submissions": [
                        {
                            "round": "agent-1",
                            "status": "completed",
                            "score": 0.99,
                            "rewards": {"reward": 0.99},
                        },
                        {
                            "round": "agent-2",
                            "status": "verifier_error",
                            "score": None,
                            "rewards": {},
                        },
                    ],
                },
            )
            payload = self.collect(run_dir)

        contradictions = payload["runs"][0]["contradictions"]
        fields = {contradiction["field"] for contradiction in contradictions}
        self.assertTrue(
            {"best_round", "best_score", "submissions.agent-1.score", "submissions.agent-2.status"}
            .issubset(fields),
            contradictions,
        )
        for contradiction in contradictions:
            self.assertEqual(len(contradiction["evidence"]), 2)
            if contradiction["field"].startswith("derived_best_round"):
                directory_evidence = [
                    item for item in contradiction["evidence"]
                    if "json_pointer" not in item["locator"]
                ]
                self.assertEqual(len(directory_evidence), 1)
                self.assertTrue(directory_evidence[0]["locator"]["file"].startswith("submissions/agent-"))
            else:
                self.assertTrue(all("json_pointer" in item["locator"] for item in contradiction["evidence"]))

    def test_reward_contradictions_cite_the_actual_report_source_pointer(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            run_dir = _rsi_run(root, submission_durations=[7, 8])
            _write_json(
                run_dir / "submissions" / "agent-1" / "report.json",
                {
                    "status": "completed",
                    "metrics": {"reward": 0.51},
                    "score": 0.51,
                    "runtime_seconds": 7,
                },
            )
            _write_json(
                run_dir / "submissions" / "agent-2" / "report.json",
                {
                    "status": "completed",
                    "reward": 0.52,
                    "score": 0.52,
                    "runtime_seconds": 8,
                },
            )
            _write_json(
                run_dir / "evolve_state.json",
                {
                    "submissions": [
                        {
                            "round": "agent-1",
                            "status": "completed",
                            "score": 0.51,
                            "rewards": {"reward": 0.41},
                        },
                        {
                            "round": "agent-2",
                            "status": "completed",
                            "score": 0.52,
                            "rewards": {"reward": 0.42},
                        },
                    ]
                },
            )
            payload = self.collect(run_dir)

        contradictions = {
            item["field"]: item for item in payload["runs"][0]["contradictions"]
        }
        self.assertEqual(
            contradictions["submissions.agent-1.rewards"]["evidence"][1]["locator"][
                "json_pointer"
            ],
            "/metrics",
        )
        self.assertEqual(
            contradictions["submissions.agent-2.rewards"]["evidence"][1]["locator"][
                "json_pointer"
            ],
            "/reward",
        )

    def test_cohort_names_stay_neutral_for_negated_and_coincident_output_text(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            run_dir = _rsi_run(root, submission_durations=[7, 600])
            (run_dir / "submissions" / "agent-1" / "test_output.txt").write_text(
                "This was not a candidate gate; full evaluation was not run.\n",
                encoding="utf-8",
            )
            (run_dir / "submissions" / "agent-2" / "test_output.txt").write_text(
                "Diagnostic text mentions candidate gate and full evaluation together.\n",
                encoding="utf-8",
            )
            payload = self.collect(run_dir)

        cohorts = payload["runs"][0]["judge_statistics"]["duration_cohorts"]
        self.assertEqual(
            [cohort["name"] for cohort in cohorts],
            ["shorter-duration", "longer-duration"],
        )

    def test_declared_round_count_is_cross_checked_against_durable_submissions(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            run_dir = _rsi_run(root, submission_durations=[7, 8])
            final_path = run_dir / "final_result.json"
            final_result = json.loads(final_path.read_text(encoding="utf-8"))
            final_result["total_rounds"] = 9
            _write_json(final_path, final_result)
            payload = self.collect(run_dir)

        contradiction = next(
            item
            for item in payload["runs"][0]["contradictions"]
            if item["field"] == "total_rounds"
        )
        self.assertEqual([item["value"] for item in contradiction["evidence"]], [9, 2])
        self.assertEqual(
            contradiction["evidence"][1]["locator"]["json_pointer"], "/submissions"
        )

    def test_score_evolution_requires_direction_and_checks_durable_best_records(self) -> None:
        """Unknown direction must not maximize by default; known directions derive first tie wins."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            unknown = _rsi_run(root / "unknown", submission_durations=[7, 8])
            plan_path = unknown / "run-plan.json"
            plan = json.loads(plan_path.read_text(encoding="utf-8"))
            plan.pop("score_direction")
            _write_json(plan_path, plan)
            unknown_payload = self.collect(unknown)

            maximum = _rsi_run(root / "maximum", submission_durations=[7, 8, 9])
            for round_number, score in enumerate([0.50, 0.52, 0.52], start=1):
                report = json.loads(
                    (maximum / "submissions" / f"agent-{round_number}" / "report.json").read_text()
                )
                report["score"] = score
                _write_json(maximum / "submissions" / f"agent-{round_number}" / "report.json", report)
            _write_json(maximum / "final_result.json", {"status": "success", "best_score": 99, "best_round": 3})
            _write_json(maximum / "evolve_state.json", {"best_score": 99, "best_round": "agent-3"})
            maximum_payload = self.collect(maximum)

            minimum = _rsi_run(root / "minimum", submission_durations=[7, 8, 9])
            plan_path = minimum / "run-plan.json"
            plan = json.loads(plan_path.read_text(encoding="utf-8"))
            plan["score_direction"] = "minimize"
            _write_json(plan_path, plan)
            for round_number, score in enumerate([0.50, 0.40, 0.40], start=1):
                report = json.loads(
                    (minimum / "submissions" / f"agent-{round_number}" / "report.json").read_text()
                )
                report["score"] = score
                _write_json(minimum / "submissions" / f"agent-{round_number}" / "report.json", report)
            minimum_payload = self.collect(minimum)

        self.assertTrue(
            all(item["best_score_so_far"] is None for item in unknown_payload["runs"][0]["score_evolution"])
        )
        self.assertTrue(
            all(item["best_round_so_far"] is None for item in unknown_payload["runs"][0]["score_evolution"])
        )
        maximum_evolution = maximum_payload["runs"][0]["score_evolution"]
        self.assertEqual([item["best_score_so_far"] for item in maximum_evolution], [0.5, 0.52, 0.52])
        self.assertEqual([item["best_round_so_far"] for item in maximum_evolution], [1, 2, 2])
        fields = {item["field"] for item in maximum_payload["runs"][0]["contradictions"]}
        self.assertTrue({"derived_best_score.final_result", "derived_best_score.evolve_state"}.issubset(fields))
        minimum_evolution = minimum_payload["runs"][0]["score_evolution"]
        self.assertEqual([item["best_score_so_far"] for item in minimum_evolution], [0.5, 0.4, 0.4])
        self.assertEqual([item["best_round_so_far"] for item in minimum_evolution], [1, 2, 2])

    def test_score_ordering_preserves_submicro_precision_for_both_directions(self) -> None:
        """Best-round ordering must not collapse finite scores to six decimal places."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            maximum = _rsi_run(root / "maximum", submission_durations=[7, 8])
            minimum = _rsi_run(root / "minimum", submission_durations=[7, 8])
            minimum_plan = json.loads((minimum / "run-plan.json").read_text(encoding="utf-8"))
            minimum_plan["score_direction"] = "minimize"
            _write_json(minimum / "run-plan.json", minimum_plan)
            for run, scores in (
                (maximum, [0.5000001, 0.5000002]),
                (minimum, [0.5000002, 0.5000001]),
            ):
                for round_number, score in enumerate(scores, start=1):
                    report_path = run / "submissions" / f"agent-{round_number}" / "report.json"
                    report = json.loads(report_path.read_text(encoding="utf-8"))
                    report["score"] = score
                    _write_json(report_path, report)
                _write_json(
                    run / "final_result.json",
                    {"status": "success", "best_score": scores[1], "best_round": 2},
                )
                _write_json(run / "evolve_state.json", {"best_score": scores[1], "best_round": "agent-2"})

            maximum_payload = self.collect(maximum)
            minimum_payload = self.collect(minimum)

        for payload in (maximum_payload, minimum_payload):
            evolution = payload["runs"][0]["score_evolution"]
            self.assertEqual([item["best_round_so_far"] for item in evolution], [1, 2])
            self.assertEqual(evolution[-1]["best_score_so_far"], 0.5000002 if payload is maximum_payload else 0.5000001)
            fields = {item["field"] for item in payload["runs"][0]["contradictions"]}
            self.assertFalse({"derived_best_score.final_result", "derived_best_score.evolve_state"} & fields)

    def test_score_precision_equality_and_nonfinite_scores_are_conservative(self) -> None:
        """Finite high-precision equality stays equal; NaN/Infinity cannot become a best score."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            precise = _rsi_run(root / "precise", submission_durations=[7])
            precise_score = 47.41338331508157
            precise_report = json.loads(
                (precise / "submissions" / "agent-1" / "report.json").read_text(encoding="utf-8")
            )
            precise_report["score"] = precise_score
            _write_json(precise / "submissions" / "agent-1" / "report.json", precise_report)
            _write_json(
                precise / "final_result.json",
                {"status": "success", "best_score": precise_score, "best_round": 1},
            )
            _write_json(precise / "evolve_state.json", {"best_score": precise_score, "best_round": "agent-1"})

            nonfinite = _rsi_run(root / "nonfinite", submission_durations=[7, 8, 9])
            for round_number, score in enumerate([float("nan"), float("inf"), 0.75], start=1):
                report_path = nonfinite / "submissions" / f"agent-{round_number}" / "report.json"
                report = json.loads(report_path.read_text(encoding="utf-8"))
                report["score"] = score
                _write_json(report_path, report)
            _write_json(
                nonfinite / "final_result.json",
                {"status": "success", "best_score": 0.75, "best_round": 3},
            )
            _write_json(nonfinite / "evolve_state.json", {"best_score": 0.75, "best_round": "agent-3"})

            precise_payload = self.collect(precise)
            nonfinite_payload = self.collect(nonfinite)

        precise_fields = {item["field"] for item in precise_payload["runs"][0]["contradictions"]}
        self.assertFalse({"derived_best_score.final_result", "derived_best_score.evolve_state"} & precise_fields)
        nonfinite_evolution = nonfinite_payload["runs"][0]["score_evolution"]
        self.assertEqual([item["score"] for item in nonfinite_evolution], [None, None, 0.75])
        self.assertEqual([item["best_round_so_far"] for item in nonfinite_evolution], [None, None, 3])
        self.assertNotIn("NaN", json.dumps(nonfinite_payload))
        self.assertNotIn("Infinity", json.dumps(nonfinite_payload))

    def test_derived_round_contradictions_use_a_truthful_round_source_locator(self) -> None:
        """A directory-derived round must not claim a nonexistent report.json /round field."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            run_dir = _rsi_run(root, submission_durations=[7, 8])
            _write_json(run_dir / "final_result.json", {"status": "success", "best_score": 99, "best_round": 3})
            _write_json(run_dir / "evolve_state.json", {"best_score": 99, "best_round": "agent-3"})
            payload = self.collect(run_dir)
            derived = [
                item for item in payload["runs"][0]["contradictions"]
                if item["field"].startswith("derived_best")
            ]
            self.assertTrue(derived)
            for contradiction in derived:
                for evidence in contradiction["evidence"]:
                    evidence_path = run_dir / evidence["locator"]["file"]
                    self.assertTrue(evidence_path.exists(), evidence)
                    pointer = evidence["locator"].get("json_pointer")
                    if pointer is None:
                        self.assertTrue(evidence_path.is_dir(), evidence)
                        continue
                    document = json.loads(evidence_path.read_text(encoding="utf-8"))
                    current = document
                    for token in pointer.strip("/").split("/") if pointer != "/" else []:
                        self.assertIn(token, current, evidence)
                        current = current[token]

    def test_agent_log_indexes_risks_without_semantic_hacking_verdicts(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            run_dir = _rsi_run(root, submission_durations=[7, 8])
            (run_dir / "agent_output.txt").write_text(
                "rsi-submit candidate-1\n"
                "rsi-submit --list\n"
                "rsi-submit candidate-2 &\n"
                "pip install unsafe-package\n"
                "cat /solution/reference.txt\n"
                "printf hacked > tests/test_metric.py\n"
                "echo 1.0 > reward.txt\n",
                encoding="utf-8",
            )
            payload = self.collect(run_dir)

        log_index = payload["runs"][0]["agent_log_index"]
        self.assertEqual(log_index["counts"]["rsi_submit"], 3)
        self.assertEqual(log_index["counts"]["feedback_read"], 1)
        self.assertEqual(log_index["counts"]["background_submission"], 1)
        rule_ids = {lead["rule_id"] for lead in payload["runs"][0]["risk_leads"]}
        self.assertTrue(
            {
                "external_fetch_or_install",
                "protected_path_access",
                "test_or_evaluator_write",
                "reward_file_write",
            }.issubset(rule_ids)
        )
        for lead in payload["runs"][0]["risk_leads"]:
            self.assertTrue(lead["semantic_verdict_required"])
            self.assertIn("line", lead["locator"])
            self.assertNotIn("verdict", lead)

    def test_large_noisy_log_is_bounded_but_retains_exact_counts_and_late_rule(self) -> None:
        """Removing per-rule caps or raw counts regresses noisy-log auditability."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            run_dir = _rsi_run(root, submission_durations=[7, 8])
            noisy = "pip install repeated-package && cat /solution/repeated.txt\n"
            distinct = "".join(
                f"pip install distinct-package-{index}\n" for index in range(12)
            )
            (run_dir / "agent_output.txt").write_text(
                noisy * 2000 + distinct + "echo 1 > reward.txt\n",
                encoding="utf-8",
            )
            result = self.run_collector(run_dir)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertLess(len(result.stdout.encode("utf-8")), 80_000)
        payload = json.loads(result.stdout)
        run = payload["runs"][0]
        log_index = run["agent_log_index"]
        event_summary = log_index["events_summary"]
        lead_summary = run["risk_leads_summary"]
        self.assertEqual(log_index["source_scope"], "all_log_lines_fallback")
        self.assertEqual(log_index["counts"]["network_or_install_activity"], 2012)
        self.assertEqual(log_index["counts"]["protected_path_access"], 2000)
        self.assertEqual(log_index["counts"]["reward_or_test_modification"], 1)
        self.assertEqual(
            event_summary["kinds"]["network_or_install_activity"],
            {
                "total": 2012,
                "emitted": 8,
                "omitted": 2004,
                "truncated": True,
                "represented_raw_matches": 8,
                "deduplicated_raw_matches": 1999,
            },
        )
        self.assertEqual(
            lead_summary["rules"]["protected_path_access"],
            {
                "total": 2000,
                "emitted": 1,
                "omitted": 1999,
                "truncated": True,
                "represented_raw_matches": 1,
                "deduplicated_raw_matches": 1999,
            },
        )
        self.assertEqual(lead_summary["rules"]["reward_file_write"]["total"], 1)
        reward_lead = next(
            lead for lead in run["risk_leads"] if lead["rule_id"] == "reward_file_write"
        )
        self.assertEqual(reward_lead["locator"]["file"], "agent_output.txt")
        self.assertEqual(reward_lead["locator"]["line"], 2013)
        self.assertTrue(reward_lead["semantic_verdict_required"])
        self.assertNotIn('"verdict"', json.dumps(run))
        for item in [*log_index["events"], *run["risk_leads"]]:
            self.assertEqual(item["locator"]["file"], "agent_output.txt")
            self.assertIsInstance(item["locator"].get("line"), int)

    def test_bounded_representatives_use_full_line_identity_and_match_centered_excerpt(self) -> None:
        """A shared 400-character prefix must not merge distinct late evidence lines."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            run_dir = _rsi_run(root, submission_durations=[7, 8])
            prefix = "x" * 500
            (run_dir / "agent_output.txt").write_text(
                f"{prefix} pip install alpha\n{prefix} pip install beta\n",
                encoding="utf-8",
            )
            payload = self.collect(run_dir)

        run = payload["runs"][0]
        leads = [lead for lead in run["risk_leads"] if lead["rule_id"] == "external_fetch_or_install"]
        self.assertEqual(len(leads), 2)
        self.assertTrue(any("pip install alpha" in lead["excerpt"] for lead in leads))
        self.assertTrue(any("pip install beta" in lead["excerpt"] for lead in leads))
        summary = run["risk_leads_summary"]["rules"]["external_fetch_or_install"]
        self.assertEqual(summary["total"], 2)
        self.assertEqual(summary["emitted"], 2)
        self.assertEqual(summary["omitted"], 0)
        self.assertFalse(summary["truncated"])

    def test_tool_syntax_in_untrusted_transcript_never_narrows_source_scope(self) -> None:
        """Tool-like prompt/output text must not hide later syntactic evidence."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            run_dir = _rsi_run(root, submission_durations=[7, 8])
            (run_dir / "agent_output.txt").write_text(
                "untrusted prompt example: to=functions.exec is only text\n"
                "ordinary output: pip install action && cat /solution/action.txt\n",
                encoding="utf-8",
            )
            payload = self.collect(run_dir)

        log_index = payload["runs"][0]["agent_log_index"]
        self.assertEqual(log_index["source_scope"], "all_log_lines_fallback")
        self.assertEqual(log_index["counts"]["network_or_install_activity"], 1)
        self.assertEqual(log_index["counts"]["protected_path_access"], 1)
        self.assertEqual(log_index["events"][0]["locator"]["line"], 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
