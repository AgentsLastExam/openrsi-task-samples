from __future__ import annotations

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from types import ModuleType
import unittest
from unittest import mock

import test_publication_watch as watch_tests


ROOT = Path(__file__).resolve().parents[1]
SKILLS = ROOT / ".agents/skills"
PACKAGES = ("multi-node-harbor-task-agent", "cluster-harbor-task-validator", "cluster-rsi-task-runner")
SCRIPTS = SKILLS / PACKAGES[-1] / "scripts"
HARNESS = Path(os.environ.get("RSI_HARNESS_ROOT", str(ROOT.parent / "RSI-Harness")))
FIXTURE = ROOT / "tests/fixtures/representative-task"


def load_script(name, package=PACKAGES[-1]):
    scripts = SKILLS / package / "scripts"
    with mock.patch.dict(sys.modules), mock.patch.object(sys, "path", [str(scripts), *sys.path]):
        for dependency in ("validate_task", "check_runtime_env", "publish_run_logs", "split_run_log"):
            sys.modules.pop(dependency, None)
        spec = importlib.util.spec_from_file_location(f"multi_node_{name}", scripts / f"{name}.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        return module


class PackageParityTests(unittest.TestCase):
    def test_shared_helpers_remain_identical_to_single_node(self):
        for package in PACKAGES[1:]:
            for origin, names in {
                "rsi-task-runner": ("publish_run_logs.py", "split_run_log.py", "check_runtime_env.py"),
                "harbor-task-validator": ("project_budget.py", "runtime_dryrun.py"),
            }.items():
                for name in names:
                    with self.subTest(package=package, name=name):
                        self.assertEqual((SKILLS / package / "scripts" / name).read_bytes(),
                                         (SKILLS / origin / "scripts" / name).read_bytes())

    def test_shared_cluster_helpers_do_not_diverge(self):
        for package in PACKAGES:
            for name in ("preflight_task.py", "check_runtime_env.py"):
                self.assertEqual((SKILLS / package / "scripts" / name).read_bytes(), (SCRIPTS / name).read_bytes())
        for name in ("publish_cluster_logs.py", "site_check.sh"):
            self.assertEqual((SKILLS / PACKAGES[1] / "scripts" / name).read_bytes(), (SCRIPTS / name).read_bytes())
        for name in ("cluster-execution.md", "site-profile.md", "run-workflow.md", "validation-workflow.md"):
            self.assertEqual((SKILLS / PACKAGES[1] / "references" / name).read_bytes(),
                             (SKILLS / PACKAGES[2] / "references" / name).read_bytes())

    def test_site_check_is_valid_and_generic(self):
        script = SCRIPTS / "site_check.sh"
        subprocess.run(["bash", "-n", str(script)], check=True)
        body = script.read_text()
        probes = re.findall(r"<<'PY'\n(.*?)\nPY\n", body, re.S)
        self.assertEqual(len(probes), 3)
        for probe in probes:
            compile(probe, "site_check probe", "exec")
        reference = (SKILLS / PACKAGES[1] / "references/cluster-execution.md").read_text()
        for setting in ("host_namespaces", "conmon", "storage_driver", "network_isolation",
                        "process_namespaces", "gpu_option", "request_tmp", "run_walltime_limit"):
            self.assertIn(setting, body)
            self.assertIn(setting, reference)
        self.assertIn("scripts/site_check.sh", reference)
        self.assertIn("isolation_check.json", reference)

    def test_generator_accepts_both_profiles_unlimited_and_approved_judge_network(self):
        for profile in ("bluevela", "slurm"):
            with self.subTest(profile=profile), tempfile.TemporaryDirectory() as tmp:
                task = Path(tmp) / "representative-task"
                shutil.copytree(FIXTURE, task)
                p = task / "README.md"
                p.write_text(p.read_text().replace("--cluster slurm", f"--cluster {profile}"))
                p = task / "task.toml"
                p.write_text(p.read_text().replace('[verifier]\ntimeout_sec = 60.0\nnetwork_mode = "no-network"',
                                                   '[verifier]\ntimeout_sec = 60.0\nnetwork_mode = "public"'))
                result = subprocess.run([sys.executable, str(SKILLS / PACKAGES[0] / "scripts/validate_task.py"),
                                         str(task), "--json"], capture_output=True, text=True)
                payload = json.loads(result.stdout)
                self.assertEqual(payload["errors"], 0, payload)
                self.assertEqual(payload["warnings"], 0, payload)
                # Runtime portability applies equally to either scheduler.
                p = task / "solution/solve.sh"
                p.write_text(p.read_text() + "\nbjobs\nsrun hostname\n")
                result = subprocess.run([sys.executable, str(SKILLS / PACKAGES[0] / "scripts/validate_task.py"),
                                         str(task), "--json"], capture_output=True, text=True)
                self.assertIn("TASK_CLUSTER_RUNTIME_FORBIDDEN", {f["code"] for f in json.loads(result.stdout)["findings"]})


@unittest.skipUnless((HARNESS / "src/rsi_harness/cluster/bluevela/adapter.py").is_file(), "set RSI_HARNESS_ROOT")
class MultiNodePlanTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.task = Path(self.tmp.name) / FIXTURE.name
        shutil.copytree(FIXTURE, self.task)
        self.tool = load_script("preflight_task")

    def plan(self, **kwargs):
        kwargs.setdefault("cluster", "slurm")
        return self.tool.build_plan(self.task, harness_root=HARNESS, **kwargs)

    def test_each_stage_planner_runs_standalone_for_lsf_and_slurm(self):
        before = {p.relative_to(self.task): p.read_bytes() for p in self.task.rglob("*") if p.is_file()}
        isolated_cwd = Path(self.tmp.name) / "isolated"
        isolated_cwd.mkdir()
        for package in PACKAGES:
            for cluster, scheduler in (("bluevela", "lsf"), ("slurm", "slurm")):
                with self.subTest(package=package, scheduler=scheduler):
                    result = subprocess.run(
                        [sys.executable, str(SKILLS / package / "scripts/preflight_task.py"),
                         str(self.task), "--harness-root", str(HARNESS), "--cluster", cluster, "--json"],
                        cwd=isolated_cwd, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
                        capture_output=True, text=True, check=False, timeout=30,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    plan = json.loads(result.stdout)
                    self.assertEqual(plan["profile"]["scheduler_kind"], scheduler)
                    self.assertEqual(plan["resource_plan"]["work_gpus"], 32)
                    self.assertEqual(plan["resource_plan"]["judge_gpus"], 8)
                    self.assertEqual(plan["publication"]["interval_seconds"], 1800)
                    self.assertIsNone(plan["task_contract"]["max_submissions"])
                    self.assertEqual(plan["task_contract"]["agent_timeout_sec"], 600)
                    self.assertTrue(plan["publication"]["validated_task_push_before_run"])
                    self.assertTrue(plan["publication"]["validation_logs_separate_commit"])
        self.assertEqual(before, {p.relative_to(self.task): p.read_bytes() for p in self.task.rglob("*") if p.is_file()})

    def test_each_stage_forwards_local_work_login_without_reading_credentials(self):
        for package in PACKAGES:
            with self.subTest(package=package):
                result = subprocess.run(
                    [sys.executable, str(SKILLS / package / "scripts/preflight_task.py"),
                     str(self.task), "--harness-root", str(HARNESS), "--cluster", "slurm",
                     "--agent-auth", "local", "--json"],
                    env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1",
                         "CODEX_HOME": str(Path(self.tmp.name) / "no-login-store")},
                    capture_output=True, text=True, check=False, timeout=30,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                plan = json.loads(result.stdout)
                self.assertEqual(plan["runtime"]["agent_auth"], "local")
                for command in plan["commands"].values():
                    self.assertEqual(command[command.index("--agent-auth") + 1], "local")
        self.assertFalse((Path(self.tmp.name) / "no-login-store").exists())

    def test_planning_does_not_depend_on_private_adapter_builders(self):
        # The selected Harness may move/rename adapter classes or private job
        # builders. The Skill compiles the task and emits a public CLI command;
        # scheduler request validation belongs to that command's dry-run.
        modules = {
            f"rsi_harness.cluster.{name}.adapter": ModuleType(f"{name}_without_private_builders")
            for name in ("slurm", "bluevela")
        }
        with mock.patch.dict(sys.modules, modules):
            for cluster in ("slurm", "bluevela"):
                with self.subTest(cluster=cluster):
                    plan = self.plan(cluster=cluster)
                    self.assertEqual(plan["static_validation"]["compiler"], "passed")
                    self.assertEqual(plan["resource_plan"]["work_gpus"], 32)
                    self.assertEqual(plan["profile"]["adapter"], cluster)
                    self.assertNotIn("scheduler_requests", plan)
                    self.assertEqual(plan["commands"]["dry_run"], [*plan["commands"]["run"], "--dry-run"])

    def test_public_dry_run_command_preserves_profile_resources_and_auth(self):
        config = self.task / "task.toml"
        config.write_text(config.read_text().replace(
            "[metadata.rsi_harness.verifier]\ngpus = 8",
            '[metadata.rsi_harness.verifier]\ngpus = 8\njudge_model = "gpt-6-astra"\n'
            'judge_model_effort = "medium"',
        ))
        profile = Path(self.tmp.name) / "site.toml"
        shutil.copy2(HARNESS / "src/rsi_harness/cluster/slurm/profile.toml", profile)
        plan = self.plan(cluster=profile, timeout=900, max_submissions=3,
                         model="gpt-6-astra", reasoning_effort="medium",
                         judge_llm_auth="api", judge_llm_api_key_env="TEST_JUDGE_API_KEY",
                         primary_reward="quality", score_direction="minimize")
        self.assertEqual(plan["commands"]["dry_run"], [
            str(HARNESS.resolve() / ".venv/bin/rsi-harness"), "run", str(self.task.resolve()),
            "--cluster", str(profile.resolve()), "--primary-reward", "quality",
            "--score-direction", "minimize", "--agent", "codex", "--model", "gpt-6-astra",
            "--reasoning-effort", "medium", "--judge-llm-auth", "api",
            "--judge-llm-api-key-env", "TEST_JUDGE_API_KEY", "--timeout", "900",
            "--max-submissions", "3", "--dry-run",
        ])
        self.assertEqual(plan["task_contract"]["agent_timeout_sec"], 900)
        self.assertEqual(plan["resource_plan"]["work_gpus"], 32)
        self.assertEqual(plan["resource_plan"]["judge_gpus"], 8)
        self.assertEqual(plan["runtime"]["judge_auth"]["status"], "configured-not-verified")
        self.assertEqual(plan["profile"]["source"], str(profile.resolve()))

    def test_default_matches_single_node_and_does_not_inherit_readme_cap(self):
        readme = self.task / "README.md"
        readme.write_text(readme.read_text() + "\nExample: `rsi-harness run task --cluster slurm --max-submissions 1`\n")
        before = {p.relative_to(self.task): p.read_bytes() for p in self.task.rglob("*") if p.is_file()}
        plan = self.plan()
        self.assertIsNone(plan["task_contract"]["max_submissions"])
        self.assertNotIn("--max-submissions", plan["commands"]["run"])
        self.assertNotIn("--timeout", plan["commands"]["run"])
        self.assertNotIn("--agent-auth", plan["commands"]["run"])
        self.assertIsNone(plan["runtime"]["agent_auth"])
        self.assertEqual(plan["task_contract"]["agent_timeout_sec"], 600)
        self.assertEqual(plan["runtime"]["model"], "gpt-6-astra")
        self.assertEqual(plan["runtime"]["reasoning_effort"], "max")
        self.assertEqual(plan["publication"]["interval_seconds"], 1800)
        self.assertEqual(plan["resource_plan"]["work_gpus"], 32)
        self.assertEqual(plan["resource_plan"]["judge_gpus"], 8)
        self.assertEqual(before, {p.relative_to(self.task): p.read_bytes() for p in self.task.rglob("*") if p.is_file()})

    def test_plan_reports_the_task_submission_budget(self):
        config = self.task / "task.toml"
        config.write_text(config.read_text().replace(
            "[metadata.rsi_harness.verifier]\ngpus = 8", "[metadata.rsi_harness.verifier]\ngpus = 8\nmax_submissions = 1"))
        plan = self.plan()
        self.assertEqual(plan["task_contract"]["max_submissions"], 1)
        self.assertNotIn("--max-submissions", plan["commands"]["run"])
        self.assertEqual(self.plan(max_submissions=4)["task_contract"]["max_submissions"], 4)

    def test_existing_task_public_judge_and_readme_without_generator_format_are_supported(self):
        config = self.task / "task.toml"
        body = config.read_text().replace('[verifier]\ntimeout_sec = 60.0\nnetwork_mode = "no-network"', '[verifier]\ntimeout_sec = 60.0\nnetwork_mode = "public"')
        config.write_text(body)
        (self.task / "README.md").write_text("Existing task. No prescribed headings or submission cap.\n")
        plan = self.plan()
        self.assertEqual(plan["static_validation"]["compiler"], "passed")
        self.assertIsNone(plan["task_contract"]["max_submissions"])

    def test_explicit_timeout_affects_both_command_and_walltime(self):
        original = self.plan()
        plan = self.plan(timeout=86400, max_submissions=7, agent="claude-code")
        self.assertEqual(plan["task_contract"]["agent_timeout_sec"], 86400)
        self.assertNotEqual(plan["resource_plan"]["run_walltime"], original["resource_plan"]["run_walltime"])
        argv = plan["commands"]["run"]
        self.assertEqual(argv[argv.index("--timeout") + 1], "86400")
        self.assertEqual(argv[argv.index("--max-submissions") + 1], "7")
        self.assertEqual(plan["runtime"]["model"], "claude-opus-5-5")
        self.assertEqual(plan["runtime"]["reasoning_effort"], "max")

    def test_rejects_missing_implicit_budget_invalid_override_and_caps(self):
        for timeout in (0, -1, float("nan"), float("inf"), True):
            with self.subTest(timeout=timeout), self.assertRaises(ValueError):
                self.plan(timeout=timeout)
        for cap in (0, -1, True, 1.5):
            with self.subTest(cap=cap), self.assertRaises(ValueError):
                self.plan(max_submissions=cap)
        config = self.task / "task.toml"
        config.write_text(config.read_text().replace("timeout_sec = 600.0", "# no Agent budget"))
        with self.assertRaises(ValueError):
            self.plan()

    def test_missing_runtime_secret_is_named_without_exposing_values(self):
        config = self.task / "task.toml"
        config.write_text(config.read_text() + '\n[environment.env]\nSERVICE_KEY = "${SLURM_RUNNER_TEST_SECRET}"\n')
        with mock.patch.dict(os.environ):
            os.environ.pop("SLURM_RUNNER_TEST_SECRET", None)
            plan = self.plan()
            self.assertFalse(plan["runtime"]["environment_ready"])
            self.assertEqual(plan["runtime"]["missing_environment"], [{"name": "SLURM_RUNNER_TEST_SECRET", "phases": ["agent", "verifier"]}])

    def test_lsf_and_slurm_preserve_resources_and_execution_defaults(self):
        lsf = self.plan(cluster="bluevela")
        slurm = self.plan(cluster="slurm")
        self.assertEqual(lsf["resource_plan"], slurm["resource_plan"])
        self.assertEqual(lsf["runtime"], slurm["runtime"])
        self.assertEqual(lsf["publication"]["scheduler"], "lsf")
        self.assertEqual(lsf["publication"]["status_binary"], "bjobs")
        self.assertIsNone(lsf["publication"]["accounting_binary"])
        for plan in (lsf, slurm):
            self.assertTrue(plan["publication"]["validated_task_push_before_run"])
            self.assertTrue(plan["publication"]["validation_logs_separate_commit"])
            self.assertEqual(plan["publication"]["interval_seconds"], 1800)
            self.assertNotIn("--gpus", plan["commands"]["run"])

    def test_cpu_work_needs_single_node_slurm(self):
        config = self.task / "task.toml"
        body = config.read_text()
        config.write_text(body.replace("gpus = 32", "gpus = 0"))
        plan = self.plan(cluster="slurm")
        self.assertEqual(plan["resource_plan"]["mode"], "single_node")
        self.assertEqual(plan["resource_plan"]["work_gpus"], 0)
        with self.assertRaisesRegex(ValueError, "single-node Slurm"):
            self.plan(cluster="bluevela")
        cpu_work = body.replace("gpus = 32", "gpus = 0")
        for refused in (
            cpu_work.replace("[metadata.rsi_harness.verifier]",
                             "[metadata.rsi_harness]\nrequire_disjoint_phase_nodes = true\n\n"
                             "[metadata.rsi_harness.verifier]"),
            cpu_work.replace("[metadata.rsi_harness.verifier]\ngpus = 8", "[metadata.rsi_harness.verifier]\ngpus = 16"),
        ):
            config.write_text(refused)
            with self.assertRaisesRegex(ValueError, "single-node Slurm"):
                self.plan(cluster="slurm")

    @unittest.skipUnless((HARNESS / "src/rsi_harness/runtime/sandbox_policy.py").is_file(), "Harness lacks sandboxes")
    def test_sandbox_needs_an_e2b_policy_and_a_single_node_judge(self):
        config = self.task / "task.toml"
        body = config.read_text()
        docker = Path(self.tmp.name) / "docker-policy.toml"
        docker.write_bytes((HARNESS / "sample_tasks/vllm-in-judge/operator-policy.toml").read_bytes())
        text = docker.read_text()
        judge = text[text.index("[environments.judge]"):text.index("[environments.run_limits]")]
        e2b = Path(self.tmp.name) / "e2b-policy.toml"
        e2b.write_text(text.replace("[environments.host]\n", '[environments.host]\nbackend = "e2b"\n')
                       .replace("[environments.judge]", '[environments.host.e2b]\napi_key_env = "E2B_API_KEY"\n'
                                "max_sandbox_hours = 2\n\n" + judge.replace("judge", "work") + "[environments.judge]"))

        def sandbox(phase):
            return (f"\n[metadata.rsi_harness.sandbox]\nversion = 2\n\n[metadata.rsi_harness.sandbox.environments.{phase}]\n"
                    'network = ["public"]\npull = true\n')

        config.write_text(body.replace("gpus = 32", "gpus = 0") + sandbox("judge"))
        plan = self.plan(sandbox_policy=e2b)
        self.assertEqual(plan["resource_plan"]["mode"], "single_node")
        for argv in (plan["commands"]["run"], plan["commands"]["dry_run"]):
            self.assertEqual(argv[argv.index("--sandbox-policy") + 1], str(e2b.resolve()))
        self.assertEqual(plan["fingerprints"]["sandbox_policy_sha256"], hashlib.sha256(e2b.read_bytes()).hexdigest())
        self.assertEqual(plan["task_contract"]["sandbox_phases"], ["judge"])
        # Like the private-builders test: adapter classes may move.
        adapters = {f"rsi_harness.cluster.{name}.adapter": ModuleType(name) for name in ("slurm", "bluevela")}
        with mock.patch.dict(sys.modules, adapters):
            self.assertEqual(self.plan(sandbox_policy=e2b)["task_contract"]["sandbox_phases"], ["judge"])
        with (mock.patch.dict(sys.modules, {"rsi_harness.runtime.sandbox_policy": None}),
              self.assertRaisesRegex(ValueError, "lacks cluster sandbox support")):
            self.plan(sandbox_policy=e2b)
        sandbox_contract = plan["fingerprints"]["harness_contract_sha256"]
        with self.assertRaisesRegex(ValueError, "--sandbox-policy"):
            self.plan()
        with self.assertRaisesRegex(ValueError, 'backend = "e2b"'):
            self.plan(sandbox_policy=docker)
        config.write_text(body + sandbox("judge"))
        with self.assertRaisesRegex(ValueError, "multi-node"):
            self.plan(sandbox_policy=e2b)
        config.write_text(body + sandbox("work"))
        plan = self.plan(sandbox_policy=e2b)
        self.assertEqual(plan["resource_plan"]["mode"], "multi_node")
        self.assertEqual(plan["task_contract"]["sandbox_phases"], ["work"])
        config.write_text(body)
        with self.assertRaisesRegex(ValueError, "only for a task with a sandbox table"):
            self.plan(sandbox_policy=e2b)
        plain = self.plan()["fingerprints"]
        self.assertIsNone(plain["sandbox_policy_sha256"])
        self.assertNotEqual(plain["harness_contract_sha256"], sandbox_contract)
        args = self.tool.parse_args([str(self.task), "--harness-root", "h", "--cluster", "slurm",
                                     "--sandbox-policy", "p", "--json"])
        self.assertEqual(args.sandbox_policy, Path("p"))

    def test_clean_image_false_and_allowlist_stay_local(self):
        config = self.task / "task.toml"
        body = config.read_text()
        verifier = '[verifier]\ntimeout_sec = 60.0\nnetwork_mode = "no-network"'
        self.assertIn(verifier, body)
        # Older exported compilers reject the unsupported metadata before the
        # cluster planner. Either version must refuse it, never execute it.
        for refused, message in (
            (body.replace("[metadata.rsi_harness.verifier]",
                          "[metadata.rsi_harness.verifier]\nclean_image = false"), "always start clean|unknown verifier metadata"),
            (body.replace(verifier, verifier.replace('"no-network"', '"allowlist"\nallowed_hosts = ["api.example.com"]')),
             "allowlist"),
        ):
            config.write_text(refused)
            with self.assertRaisesRegex(ValueError, message):
                self.plan(cluster="slurm")

    def test_lsf_does_not_require_slurm_adapter(self):
        real_is_file = Path.is_file
        with mock.patch.object(Path, "is_file", lambda p: False if str(p).endswith("/cluster/slurm/adapter.py") else real_is_file(p)):
            self.assertEqual(self.plan(cluster="bluevela")["profile"]["scheduler_kind"], "lsf")
            with self.assertRaisesRegex(ValueError, "lacks the selected slurm"):
                self.plan(cluster="slurm")

    def test_scheduler_fallback_uses_native_states_and_cannot_change_resources(self):
        for backend, cluster, pending, terminal in (("lsf", "bluevela", "PEND", "EXIT"),
                                                     ("slurm", "slurm", "PENDING", "CANCELLED")):
            with self.subTest(backend=backend):
                base = Path(self.tmp.name) / f"{backend}-base.toml"
                base.write_bytes((HARNESS / f"src/rsi_harness/cluster/{cluster}/profile.toml").read_bytes())
                fallback = base.with_name(f"{backend}-fallback.toml")
                fallback.write_text(re.sub(r'(?m)^(queue|partition) = .*$', r'\1 = "other"', base.read_text()))
                evidence = {"default_job_id": "42", "base_profile_sha256": hashlib.sha256(base.read_bytes()).hexdigest(),
                            "work_gpus": 32, "judge_gpus": 8, "declared_wait_seconds": 60,
                            "observations": [{"observed_at": "2026-01-01T00:00:00Z", "status": pending, "reason": "capacity"},
                                             {"observed_at": "2026-01-01T00:01:00Z", "status": pending, "reason": "capacity"}],
                            "inactive_confirmation": {"job_id": "42", "observed_at": "2026-01-01T00:02:00Z",
                                                      "status": terminal, "reason": "owned job cancelled"}}
                kwargs = dict(cluster=fallback, base_cluster=base, scheduler_policy="allocation-fallback",
                              allocation_evidence=json.dumps(evidence))
                plan = self.plan(**kwargs)
                self.assertEqual(plan["resource_plan"]["total_gpus"], 40)
                evidence["inactive_confirmation"]["status"] = "ZOMBI" if backend == "lsf" else "RUNNING"
                with self.assertRaises(ValueError):
                    self.plan(**{**kwargs, "allocation_evidence": json.dumps(evidence)})
                fallback.write_text(fallback.read_text().replace("gpus_per_node = 8", "gpus_per_node = 4"))
                with self.assertRaises(ValueError):
                    self.plan(**kwargs)


class SlurmPublicationTests(unittest.TestCase):
    # Reuse the single-node publisher's real local-Git integration fixture.
    setUp = watch_tests.PublicationWatchTests.setUp
    git = watch_tests.PublicationWatchTests.git
    stop = watch_tests.PublicationWatchTests.stop
    remote_json = watch_tests.PublicationWatchTests.remote_json
    _shared_watch_test = watch_tests.PublicationWatchTests.test_periodic_upload_occurs_while_harness_alive_then_final_flush

    def scheduler_files(self, *, state="COMPLETED", active="", manifest_state="completed"):
        self.info = self.root / "RUN_INFO.json"
        self.info.write_text(json.dumps({"run_id": self.run.name, "state": manifest_state,
                                        "build_job_id": "41", "run_job_id": "42"}))
        self.queue = self.root / "queue.txt"
        self.queue.write_text(active)
        self.accounting = self.root / "accounting.txt"
        self.accounting.write_text(f"41|COMPLETED\n42|{state}\n42.batch|COMPLETED\n")
        self.binaries = []
        for name, output in (("squeue", self.queue), ("sacct", self.accounting)):
            path = self.root / name
            path.write_text(f"#!{sys.executable}\nfrom pathlib import Path\nprint(Path({str(output)!r}).read_text(), end='')\n")
            path.chmod(0o700)
            self.binaries.append(path)

    def command(self, mode):
        return [sys.executable, str(SCRIPTS / "publish_cluster_logs.py"), mode, "--scheduler", "slurm",
                "--repo", str(self.repo), "--run-dir", str(self.run),
                "--remote", "origin", "--branch", "main", "--run-info", str(self.info),
                "--status-binary", str(self.binaries[0]), "--accounting-binary", str(self.binaries[1])]

    def invoke(self, *, final=False):
        return subprocess.run(self.command("once") + (["--final"] if final else []),
                              capture_output=True, text=True, timeout=20)

    def test_progress_while_remote_job_active_but_final_requires_terminal_allocations(self):
        self.scheduler_files(active="42|RUNNING\n")
        (self.task / "final_result.json").write_text('{"status":"completed"}')
        head = self.git(self.repo, "rev-parse", "HEAD").stdout
        (self.repo / "unrelated.txt").write_text("user work\n")
        self.git(self.repo, "add", "unrelated.txt")
        index = self.git(self.repo, "diff", "--cached").stdout
        self.assertEqual(self.invoke().returncode, 0)
        self.assertEqual(self.remote_json("publication.json")["phase"], "running")
        blocked = self.invoke(final=True)
        self.assertEqual(blocked.returncode, 2, blocked)
        self.assertIn("still visible", blocked.stderr)
        self.queue.write_text("")
        self.assertEqual(self.invoke(final=True).returncode, 0)
        self.assertEqual(self.remote_json("publication.json")["phase"], "final")
        self.assertEqual(self.git(self.repo, "rev-parse", "HEAD").stdout, head)
        self.assertEqual(self.git(self.repo, "diff", "--cached").stdout, index)
        self.assertNotIn("unrelated.txt", self.git(self.remote, "ls-tree", "-r", "--name-only", "main").stdout)

    def test_resume_reopens_final_publication_and_checks_all_attempts(self):
        self.scheduler_files()
        self.assertEqual(self.invoke(final=True).returncode, 0)
        self.assertEqual(self.remote_json("publication.json")["phase"], "final")
        info = json.loads(self.info.read_text())
        info.update(attempt=2, run_job_id="43", state="running",
                    attempt_jobs={"1": "42", "2": "43"})
        self.info.write_text(json.dumps(info))
        self.queue.write_text("43|RUNNING\n")
        (self.task / "agent_output.txt").write_text("second attempt\n")
        self.assertEqual(self.invoke().returncode, 0)
        self.assertEqual(self.remote_json("publication.json")["phase"], "running")
        self.assertEqual(self.invoke(final=True).returncode, 2)
        info["state"] = "completed"
        self.info.write_text(json.dumps(info))
        self.queue.write_text("")
        self.accounting.write_text("41|COMPLETED\n43|COMPLETED\n")
        self.assertEqual(self.invoke(final=True).returncode, 2)  # missing attempt 1
        self.accounting.write_text("41|COMPLETED\n42|FAILED\n43|COMPLETED\n")
        self.assertEqual(self.invoke(final=True).returncode, 0)
        self.assertEqual(self.remote_json("publication.json")["phase"], "final")
        # Even a remembered final must recheck terminal evidence on retry.
        self.queue.write_text("43|PENDING\n")
        self.assertEqual(self.invoke().returncode, 2)

    def test_legacy_final_state_and_malformed_attempts_fail_safely(self):
        self.scheduler_files()
        self.assertEqual(self.invoke(final=True).returncode, 0)
        state_path = self.repo / ".rsi-harness/log-publication/watch-run/state.json"
        state = json.loads(state_path.read_text())
        state.pop("cluster_attempt")
        state["pending_final"] = True
        state_path.write_text(json.dumps(state))
        info = json.loads(self.info.read_text())
        info.update(attempt=2, run_job_id="43", state="running")
        self.info.write_text(json.dumps(info))
        self.assertEqual(self.invoke().returncode, 0)
        self.assertEqual(self.remote_json("publication.json")["phase"], "running")
        info["state"] = "completed"
        for invalid in (["42"], {"1": None}, {"zero": "42"}):
            info["attempt_jobs"] = invalid
            self.info.write_text(json.dumps(info))
            self.assertEqual(self.invoke(final=True).returncode, 2)

    def test_accounting_steps_absence_and_mismatched_manifest_cannot_finalize(self):
        self.scheduler_files()
        for accounting in ("", "41.batch|COMPLETED\n42.batch|COMPLETED\n", "41|COMPLETED\n42|COMPLETING\n"):
            self.accounting.write_text(accounting)
            self.assertEqual(self.invoke(final=True).returncode, 2)
        self.accounting.write_text("41|COMPLETED\n42|FAILED\n")
        # Terminal failures still deserve final evidence, not a success verdict.
        self.assertEqual(self.invoke(final=True).returncode, 0)
        self.info.write_text('{"run_id":"another-run","state":"completed","run_job_id":"42"}')
        self.assertEqual(self.invoke(final=True).returncode, 2)

    def test_live_requeued_job_and_nonterminal_manifest_block_final(self):
        self.scheduler_files(state="PREEMPTED", active="42|PENDING\n")
        self.assertEqual(self.invoke(final=True).returncode, 2)
        self.queue.write_text("")
        value = json.loads(self.info.read_text())
        value["state"] = "running"
        self.info.write_text(json.dumps(value))
        self.assertEqual(self.invoke(final=True).returncode, 2)

    def test_periodic_upload_while_controller_alive_then_final_flush(self):
        self.scheduler_files()
        # This runs the same watch behavior against the Slurm CLI wrapper and fake
        # scheduler binaries, with real Git pushes to a local bare repository.
        self._shared_watch_test()


class LsfPublicationTests(unittest.TestCase):
    setUp = watch_tests.PublicationWatchTests.setUp
    git = watch_tests.PublicationWatchTests.git
    stop = watch_tests.PublicationWatchTests.stop
    remote_json = watch_tests.PublicationWatchTests.remote_json

    def scheduler_files(self):
        self.info = self.root / "RUN_INFO.json"
        self.info.write_text(json.dumps({"run_id": self.run.name, "state": "completed",
                                        "build_job_id": "41", "run_job_id": "42"}))
        self.status = self.root / "status.json"
        self.status.write_text(json.dumps({"41": "DONE", "42": "DONE"}))
        self.bjobs = self.root / "bjobs"
        self.bjobs.write_text(f'''#!{sys.executable}
import json, sys
from pathlib import Path
states = json.loads(Path({str(self.status)!r}).read_text())
assert sys.argv[1:-1] == ["-a", "-noheader", "-o", "jobid stat"]
job = sys.argv[-1]
if job not in states:
    print(f"Job <{{job}}> is not found", file=sys.stderr)
    sys.exit(255)
if states[job]: print(job, states[job])
''')
        self.bjobs.chmod(0o700)
        self.history = self.root / "history.txt"
        self.history.write_text("")
        self.bhist = self.root / "bhist"
        self.bhist.write_text(f'''#!{sys.executable}
import sys
from pathlib import Path
assert sys.argv[1:-1] == ["-a", "-l", "-n", "0"]
print(Path({str(self.history)!r}).read_text())
''')
        self.bhist.chmod(0o700)

    def command(self, mode):
        return [sys.executable, str(SCRIPTS / "publish_cluster_logs.py"), mode,
                "--repo", str(self.repo), "--run-dir", str(self.run), "--remote", "origin", "--branch", "main",
                "--run-info", str(self.info), "--scheduler", "lsf", "--status-binary", str(self.bjobs),
                "--history-binary", str(self.bhist)]

    def invoke(self, final=False):
        return subprocess.run([*self.command("once"), *(["--final"] if final else [])],
                              capture_output=True, text=True, timeout=20)

    def test_periodic_upload_while_controller_alive_then_final_flush(self):
        self.scheduler_files()
        watch_tests.PublicationWatchTests.test_periodic_upload_occurs_while_harness_alive_then_final_flush(self)

    def test_live_unknown_or_zombie_jobs_block_final_but_allow_progress(self):
        self.scheduler_files()
        (self.task / "final_result.json").write_text('{"status":"completed"}')
        for state in ("RUN", "PEND", "UNKWN", "ZOMBI", "USUSP", "", "DONE\n99 DONE"):
            self.status.write_text(json.dumps({"41": "DONE", "42": state}))
            with self.subTest(state=state):
                self.assertEqual(self.invoke().returncode, 0)
                self.assertEqual(self.invoke(final=True).returncode, 2)
        self.status.write_text(json.dumps({"41": "DONE", "42": "EXIT"}))
        self.assertEqual(self.invoke(final=True).returncode, 0)
        self.assertEqual(self.remote_json("publication.json")["phase"], "final")

    def test_purged_build_requires_exact_latest_terminal_history(self):
        self.scheduler_files()
        self.status.write_text(json.dumps({"42": "DONE"}))
        (self.task / "final_result.json").write_text('{"status":"completed"}')
        valid = "Job <41>, User <operator>\nThu Jan  1 00:00:00: Submitted from host <controller>;\nThu Jan  1 00:01:00: Done successfully.\n"
        for history in ("", valid.replace("<41>", "<99>"), valid + "Thu Jan  1 00:02:00: Requeued;\n",
                        valid + "Job <41>, User <operator>\n", valid.replace("Done successfully.", "Unknown;")):
            self.history.write_text(history)
            with self.subTest(history=history):
                self.assertEqual(self.invoke(final=True).returncode, 2)
        self.history.write_text(valid)
        self.assertEqual(self.invoke(final=True).returncode, 0)

    def test_status_failure_or_mismatched_manifest_blocks_without_diagnostics_leak(self):
        self.scheduler_files()
        self.bjobs.write_text(f'#!{sys.executable}\nimport sys\nprint("private site diagnostic", file=sys.stderr)\nsys.exit(1)\n')
        result = self.invoke(final=True)
        self.assertEqual(result.returncode, 2)
        self.assertNotIn("private site diagnostic", result.stderr)
        self.scheduler_files()
        value = json.loads(self.info.read_text())
        for change in ({"run_id": "other"}, {"state": "running"}, {"run_job_id": "42;evil"}, {"adapter": "slurm"}):
            self.info.write_text(json.dumps({**value, **change}))
            self.assertEqual(self.invoke(final=True).returncode, 2)


class ClusterCredentialTests(unittest.TestCase):
    setUp = watch_tests.PublicationWatchTests.setUp
    git = watch_tests.PublicationWatchTests.git

    def command(self, scheduler):
        return [sys.executable, str(SCRIPTS / "publish_cluster_logs.py"), "once",
                "--repo", str(self.repo), "--run-dir", str(self.run),
                "--remote", "origin", "--branch", "main", "--scheduler", scheduler,
                "--run-info", str(self.root / "RUN_INFO.json")]

    def test_both_cluster_publishers_forward_repository_credentials_to_fetch_and_push(self):
        self.git(self.repo, "config", "--local", "credential.helper", "cache --timeout=60")
        real_git = shutil.which("git")
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        calls = self.root / "git-calls.jsonl"
        # Local bare remotes normally need no auth. This shim makes both transfer
        # operations fail unless the private object store gets the configured helper.
        shim = bin_dir / "git"
        shim.write_text(f'''#!{sys.executable}
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
if "fetch" in args or "push" in args:
    assert args[:2] == ["-c", "credential.helper=cache --timeout=60"], "missing helper"
    with Path({str(calls)!r}).open("a") as stream:
        stream.write(json.dumps("fetch" if "fetch" in args else "push") + "\\n")
os.execv({real_git!r}, [{real_git!r}, *args])
''')
        shim.chmod(0o700)
        env = {**os.environ, "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"]}
        for scheduler in ("lsf", "slurm"):
            with self.subTest(scheduler=scheduler):
                calls.write_text("")
                (self.task / "agent_output.txt").write_text(f"{scheduler} trajectory\n")
                result = subprocess.run(self.command(scheduler), env=env, capture_output=True,
                                        text=True, check=False, timeout=20)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(set(map(json.loads, calls.read_text().splitlines())), {"fetch", "push"})
                published = self.git(self.remote, "show", "main:logs/runs/watch-run/test-task/agent_output.txt")
                self.assertEqual(published.stdout, f"{scheduler} trajectory\n")

    def test_cluster_publishers_reject_inline_helper_secrets_without_upload_or_disclosure(self):
        self.git(self.repo, "config", "--local", "credential.helper",
                 "!f() { echo password=fixture-inline-secret-42; }; f")
        before = self.git(self.remote, "rev-parse", "main").stdout
        for scheduler in ("lsf", "slurm"):
            with self.subTest(scheduler=scheduler):
                result = subprocess.run(self.command(scheduler), capture_output=True,
                                        text=True, check=False, timeout=20)
                self.assertEqual(result.returncode, 2)
                self.assertIn("inline secret", result.stderr)
                self.assertNotIn("fixture-inline-secret-42", result.stdout + result.stderr)
                self.assertEqual(self.git(self.remote, "rev-parse", "main").stdout, before)




class SharedCompatibilityReferencesTests(unittest.TestCase):
    def test_intake_refresh_reference_is_identical_in_standalone_packages(self):
        source = SKILLS / "harbor-task-validator/references/compatibility-refresh.md"
        for package in PACKAGES[1:]:
            reference = SKILLS / package / "references/compatibility-refresh.md"
            self.assertEqual(reference.read_bytes(), source.read_bytes())
            workflow = (reference.parent / "validation-workflow.md").read_text()
            self.assertIn("(compatibility-refresh.md)", workflow)

    def test_mac_validation_and_runner_share_limits(self):
        source = SKILLS / "harbor-task-validator/references/macos-docker-desktop.md"
        target = SKILLS / "rsi-task-runner/references/macos-docker-desktop.md"
        self.assertEqual(target.read_bytes(), source.read_bytes())


@unittest.skipUnless((HARNESS / "src/rsi_harness/cluster/kubernetes/adapter.py").is_file(),
                     "set RSI_HARNESS_ROOT to a Harness with the kubernetes adapter")
class KubernetesPlanTests(unittest.TestCase):
    setUp = MultiNodePlanTests.setUp
    plan = MultiNodePlanTests.plan

    def single_node(self):
        config = self.task / "task.toml"
        config.write_text(config.read_text().replace("gpus = 32", "gpus = 0"))

    def test_kubernetes_plans_one_pod_and_publishes_with_kubectl(self):
        with self.assertRaisesRegex(ValueError, "one Pod on one node"):
            self.plan(cluster="kubernetes")
        self.single_node()
        plan = self.plan(cluster="kubernetes")
        self.assertEqual(plan["profile"]["scheduler_kind"], "kubernetes")
        self.assertEqual(plan["profile"]["queue_or_partition"], "rsi")
        self.assertEqual(plan["resource_plan"]["mode"], "single_node")
        self.assertEqual(plan["publication"]["scheduler"], "kubernetes")
        self.assertEqual(plan["publication"]["status_binary"], "kubectl")
        self.assertEqual(plan["publication"]["kubectl_args"], ["--namespace", "rsi"])
        self.assertIsNone(plan["publication"]["accounting_binary"])

    def test_kubernetes_fallback_changes_only_placement_with_job_name_evidence(self):
        self.single_node()
        base = Path(self.tmp.name) / "base.toml"
        shutil.copy2(HARNESS / "src/rsi_harness/cluster/kubernetes/profile.toml", base)
        fallback = Path(self.tmp.name) / "fallback.toml"
        fallback.write_text(base.read_text().replace("node_selector = {}", 'node_selector = { pool = "spare" }'))
        evidence = {"default_job_id": "mt-rsi-task-codex-run-op-a1b2c3",
                    "base_profile_sha256": hashlib.sha256(base.read_bytes()).hexdigest(),
                    "work_gpus": 0, "judge_gpus": 8,
                    "terminal": {"observed_at": "2026-01-01T00:00:00Z", "status": "FAILED",
                                 "reason": "Unschedulable", "allocation_specific": True}}
        kwargs = dict(cluster=fallback, base_cluster=base, scheduler_policy="allocation-fallback")
        plan = self.plan(**kwargs, allocation_evidence=json.dumps(evidence))
        self.assertEqual(plan["scheduler_policy"]["name"], "allocation-fallback")
        for bad in ({"default_job_id": "Bad_Name"}, {"terminal": {**evidence["terminal"], "status": "EXIT"}}):
            with self.assertRaises(ValueError):
                self.plan(**kwargs, allocation_evidence=json.dumps({**evidence, **bad}))
        for field, value in (('image = "registry.example.org/rsi/runner:1"', 'image = "registry.example.org/rsi/runner:2"'),
                             ('namespace = "rsi"', 'namespace = "other"')):
            fallback.write_text(base.read_text().replace("node_selector = {}", 'node_selector = { pool = "spare" }')
                                .replace(field, value))
            with self.assertRaisesRegex(ValueError, "approved scheduling fields"):
                self.plan(**kwargs, allocation_evidence=json.dumps(evidence))


class KubernetesPublicationTests(unittest.TestCase):
    setUp = watch_tests.PublicationWatchTests.setUp
    git = watch_tests.PublicationWatchTests.git
    stop = watch_tests.PublicationWatchTests.stop
    remote_json = watch_tests.PublicationWatchTests.remote_json

    BUILD = "mt-rsi-task-codex-build-op-a1b2c3"
    RUN = "mt-rsi-task-codex-run-op-d4e5f6"

    def scheduler_files(self, conditions, **status):
        self.info = self.root / "RUN_INFO.json"
        self.info.write_text(json.dumps({"run_id": self.run.name, "state": "completed", "adapter": "kubernetes",
                                         "build_job_id": self.BUILD, "run_job_id": self.RUN}))
        self.jobs = self.root / "jobs"
        self.jobs.mkdir(exist_ok=True)
        self.write_job(self.BUILD, [{"type": "Complete", "status": "True"}])
        self.write_job(self.RUN, conditions, **status)
        self.kubectl = self.root / "kubectl"
        self.kubectl.write_text(
            f"#!{sys.executable}\nimport sys\nfrom pathlib import Path\n"
            "args = sys.argv[1:]\n"
            "assert args[:2] == ['--namespace', 'rsi'] and args[2] == 'get', args\n"
            f"root = Path({str(self.jobs)!r})\n"
            "if args[3] == 'pods':\n"
            "    job = args[4].rsplit('=', 1)[1]\n"
            "    pods = root / (job + '.pods')\n"
            "    print(pods.read_text() if pods.exists() else '{\"items\": []}'); sys.exit(0)\n"
            "path = root / args[4]\n"
            "if not path.exists():\n"
            "    print('Error from server (NotFound)', file=sys.stderr); sys.exit(1)\n"
            "print(path.read_text(), end='')\n")
        self.kubectl.chmod(0o700)

    def write_job(self, name, conditions, *, cancelled=False, pods=0, **status):
        annotations = {"rsi-harness.io/cancelled": "true"} if cancelled else {}
        (self.jobs / name).write_text(json.dumps(
            {"metadata": {"name": name, "annotations": annotations},
             "status": {"conditions": conditions, **status}}))
        (self.jobs / f"{name}.pods").write_text(json.dumps({"items": [{"metadata": {"name": "p"}}] * pods}))

    def invoke(self, *, final=False):
        command = [sys.executable, str(SCRIPTS / "publish_cluster_logs.py"), "once",
                   "--scheduler", "kubernetes", "--namespace", "rsi",
                   "--repo", str(self.repo), "--run-dir", str(self.run),
                   "--remote", "origin", "--branch", "main", "--run-info", str(self.info),
                   "--status-binary", str(self.kubectl)]
        return subprocess.run(command + (["--final"] if final else []),
                              capture_output=True, text=True, timeout=20)

    def test_final_publication_needs_every_job_terminal(self):
        self.scheduler_files([])
        (self.task / "final_result.json").write_text('{"status":"completed"}')
        self.assertEqual(self.invoke().returncode, 0)
        blocked = self.invoke(final=True)
        self.assertEqual(blocked.returncode, 2, blocked)
        self.assertIn("no confirmed terminal status", blocked.stderr)
        suspended = [{"type": "Suspended", "status": "True"}]
        self.write_job(self.RUN, suspended)  # a queue's suspension, not an end
        self.assertEqual(self.invoke(final=True).returncode, 2)
        self.write_job(self.RUN, suspended, cancelled=True, pods=1)  # still draining
        self.assertEqual(self.invoke(final=True).returncode, 2)
        self.write_job(self.RUN, suspended, cancelled=True)
        self.assertEqual(self.invoke(final=True).returncode, 0)
        self.assertEqual(self.remote_json("publication.json")["phase"], "final")

    def test_a_job_removed_after_its_ttl_is_stopped_only_without_pods(self):
        self.scheduler_files([{"type": "Failed", "status": "True"}])
        (self.jobs / self.BUILD).unlink()
        (self.jobs / f"{self.BUILD}.pods").write_text(json.dumps({"items": [{"metadata": {"name": "p"}}]}))
        blocked = self.invoke(final=True)
        self.assertEqual(blocked.returncode, 2)
        self.assertIn("gone but its Pod is not", blocked.stderr)
        (self.jobs / f"{self.BUILD}.pods").unlink()
        self.assertEqual(self.invoke(final=True).returncode, 0)

    def test_the_latest_job_must_be_found(self):
        self.scheduler_files([{"type": "Complete", "status": "True"}])
        (self.jobs / self.RUN).unlink()
        blocked = self.invoke(final=True)
        self.assertEqual(blocked.returncode, 2)
        self.assertIn("publish before its TTL", blocked.stderr)

    def test_a_malformed_job_name_is_not_confirmed(self):
        self.scheduler_files([{"type": "Failed", "status": "True"}])
        info = json.loads(self.info.read_text())
        info["build_job_id"] = "Bad_Name"
        self.info.write_text(json.dumps(info))
        blocked = self.invoke(final=True)
        self.assertEqual(blocked.returncode, 2)
        self.assertIn("exact cluster allocation IDs", blocked.stderr)

    def test_kubernetes_requires_the_namespace(self):
        self.scheduler_files([])
        result = subprocess.run([sys.executable, str(SCRIPTS / "publish_cluster_logs.py"), "once",
                                 "--scheduler", "kubernetes", "--repo", str(self.repo), "--run-dir", str(self.run),
                                 "--remote", "origin", "--branch", "main", "--run-info", str(self.info)],
                                capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 2)
        self.assertIn("--namespace", result.stderr)



@unittest.skipUnless((HARNESS / "src/rsi_harness/cluster/pbs/adapter.py").is_file()
                     and (HARNESS / "src/rsi_harness/cluster/pjm/adapter.py").is_file(),
                     "set RSI_HARNESS_ROOT to a Harness with the pbs and pjm adapters")
class BatchPlanTests(unittest.TestCase):
    setUp = MultiNodePlanTests.setUp
    plan = MultiNodePlanTests.plan

    def resize(self, work, judge):
        body = (FIXTURE / "task.toml").read_text()
        (self.task / "task.toml").write_text(
            body.replace("gpus = 32", f"gpus = {work}").replace(
                "[metadata.rsi_harness.verifier]\ngpus = 8", f"[metadata.rsi_harness.verifier]\ngpus = {judge}"))

    def test_pbs_and_pjm_plan_one_job_and_publish_with_their_status_command(self):
        for cluster, label in (("pbs", "PBS"), ("pjm", "PJM")):
            with self.assertRaisesRegex(ValueError, f"{label} runs use one job on one node"):
                self.plan(cluster=cluster)
        self.resize(2, 2)
        for cluster, kind, queue, status in (("pbs", "pbs", "gpu", "qstat"), ("pjm", "pjm", "gpu", "pjstat")):
            with self.subTest(cluster=cluster):
                plan = self.plan(cluster=cluster)
                self.assertEqual(plan["profile"]["adapter"], kind)
                self.assertEqual(plan["profile"]["scheduler_kind"], kind)
                self.assertEqual(plan["profile"]["queue_or_partition"], queue)
                self.assertEqual(plan["resource_plan"]["mode"], "single_node")
                self.assertEqual(plan["resource_plan"]["total_gpus"], 4)
                self.assertEqual(plan["publication"]["scheduler"], kind)
                self.assertEqual(plan["publication"]["status_binary"], status)
                self.assertIsNone(plan["publication"]["kubectl_args"])
                self.assertIsNone(plan["publication"]["accounting_binary"])

    def test_cpu_work_plans_on_one_job(self):
        self.resize(0, 1)
        for cluster in ("pbs", "pjm"):
            with self.subTest(cluster=cluster):
                plan = self.plan(cluster=cluster)
                self.assertEqual(plan["resource_plan"]["mode"], "single_node")
                self.assertEqual(plan["resource_plan"]["work_gpus"], 0)
        self.resize(0, 2)
        one_gpu = Path(self.tmp.name) / "one-gpu.toml"
        one_gpu.write_text((HARNESS / "src/rsi_harness/cluster/pbs/profile.toml").read_text().replace(
            "gpus_per_node = 4", "gpus_per_node = 1"))
        with self.assertRaisesRegex(ValueError, "single-node Slurm, Kubernetes, PBS or PJM"):
            self.plan(cluster=one_gpu)
        # Whole nodes hold the task's Judge GPUs beside Work's.
        self.assertEqual(self.plan(cluster="pbs")["resource_plan"]["mode"], "single_node")

    def test_controller_executable_replaces_only_the_run_command(self):
        self.resize(0, 1)
        controller = Path("/opt/compute/harness/bin/rsi-harness")
        plan = self.plan(cluster="pbs", controller_executable=controller, agent_auth="local")
        dry_run, run = plan["commands"]["dry_run"], plan["commands"]["run"]
        self.assertEqual(run[0], str(controller))
        self.assertEqual(dry_run[0], str(HARNESS.resolve() / ".venv/bin/rsi-harness"))
        self.assertEqual(dry_run[1:], [*run[1:], "--dry-run"])
        self.assertEqual(run[run.index("--agent-auth") + 1], "local")

    def test_compose_all_uses_the_harness_resolved_gpu_count(self):
        self.resize(2, 1)
        config = self.task / "task.toml"
        config.write_text(config.read_text().replace("gpus = 2\n", ""))
        (self.task / "environment/docker-compose.yaml").write_text(
            "services:\n  main:\n    build:\n      context: .\n"
            "    deploy:\n      resources:\n        reservations:\n"
            "          devices:\n            - driver: nvidia\n"
            "              count: all\n              capabilities: [gpu]\n"
        )
        for cluster in ("pbs", "pjm"):
            with self.subTest(cluster=cluster):
                profile = Path(self.tmp.name) / f"{cluster}-all.toml"
                body = (HARNESS / f"src/rsi_harness/cluster/{cluster}/profile.toml").read_text()
                body = re.sub(r"(?m)^gpus_per_node = \d+$", "gpus_per_node = 4", body)
                body = re.sub(r"(?m)^all_gpus_override = .*\n?", "", body)
                profile.write_text(body.replace("[resources]", "[resources]\nall_gpus_override = 4"))
                plan = self.plan(cluster=profile, agent_auth="local")
                self.assertEqual(plan["task_contract"]["work_gpus"], 4)
                self.assertEqual(plan["resource_plan"]["work_gpus"], 4)
                self.assertEqual(plan["resource_plan"]["total_gpus"], 4)
                self.assertEqual(plan["commands"]["run"][-2:], ["--agent-auth", "local"])
                profile.write_text(body)
                with self.assertRaisesRegex(ValueError, "numeric override"):
                    self.plan(cluster=profile)

    def test_harness_resolves_unknown_site_alias_and_the_plan_hashes_its_file(self):
        self.resize(2, 2)
        profile = Path(self.tmp.name) / "future-site.toml"
        profile.write_text((HARNESS / "src/rsi_harness/cluster/pbs/profile.toml").read_text().replace(
            'queue = "gpu"', 'queue = "research"'))
        harness = self.tool._load_harness(HARNESS)
        resolver = mock.Mock(return_value=profile)
        harness["resolve_cluster_profile_path"] = resolver
        with mock.patch.object(self.tool, "_load_harness", return_value=harness):
            plan = self.plan(cluster="future-site")
        resolver.assert_called_once_with("future-site")
        self.assertEqual(plan["profile"]["source"], str(profile))
        self.assertEqual(plan["profile"]["queue_or_partition"], "research")
        self.assertEqual(plan["fingerprints"]["profile_sha256"], hashlib.sha256(profile.read_bytes()).hexdigest())
        command = plan["commands"]["run"]
        self.assertEqual(command[command.index("--cluster") + 1], str(profile))

    def test_older_harness_registry_resolves_aliases_without_a_skill_site_list(self):
        harness = self.tool._load_harness(HARNESS)
        harness["resolve_cluster_profile_path"] = None
        harness["packaged_profiles"] = {"future-site": ("rsi_harness.cluster.pbs", "profile.toml")}
        expected = HARNESS.resolve() / "src/rsi_harness/cluster/pbs/profile.toml"
        self.assertEqual(self.tool._profile_path(harness, "future-site"), expected)
        # Even a Harness without packaged discovery still accepts exact files.
        harness["packaged_profiles"] = {}
        self.assertEqual(self.tool._profile_path(harness, expected), expected)
        with self.assertRaisesRegex(ValueError, "pass an explicit TOML path"):
            self.tool._profile_path(harness, "missing-profile")

    def fallback(self, cluster, replace):
        base = Path(self.tmp.name) / f"{cluster}-base.toml"
        base.write_bytes((HARNESS / f"src/rsi_harness/cluster/{cluster}/profile.toml").read_bytes())
        fallback = base.with_name(f"{cluster}-fallback.toml")
        body = base.read_text()
        for old, new in replace:
            self.assertIn(old, body)
            body = body.replace(old, new)
        fallback.write_text(body)
        return base, fallback

    def test_pbs_fallback_changes_queue_account_project_with_the_full_job_id(self):
        self.resize(2, 2)
        base, fallback = self.fallback("pbs", (('queue = "gpu"', 'queue = "spare"'),
                                               ('# project = "rsi"', 'project = "spare"')))
        evidence = {"default_job_id": "96979.pbs-server", "base_profile_sha256": hashlib.sha256(base.read_bytes()).hexdigest(),
                    "work_gpus": 2, "judge_gpus": 2,
                    "terminal": {"observed_at": "2026-01-01T00:00:00Z", "status": "OUT_OF_MEMORY",
                                 "reason": "node memory", "allocation_specific": True}}
        kwargs = dict(cluster=fallback, base_cluster=base, scheduler_policy="allocation-fallback")
        plan = self.plan(**kwargs, allocation_evidence=json.dumps(evidence))
        self.assertEqual(plan["scheduler_policy"]["name"], "allocation-fallback")
        self.assertEqual(plan["profile"]["project"], "spare")
        for bad in ({"default_job_id": "pbs-server.96979"}, {"terminal": {**evidence["terminal"], "status": "EXIT"}}):
            with self.assertRaises(ValueError):
                self.plan(**kwargs, allocation_evidence=json.dumps({**evidence, **bad}))
        for old, new in (("# chunk_extra = [\"host_type=gpu\"]", 'chunk_extra = ["host_type=gpu"]'),
                         ('image_cache = "/srv/rsi/harness/images"', 'image_cache = "/srv/rsi/other/images"')):
            fallback.write_text(fallback.read_text().replace(old, new))
            with self.assertRaisesRegex(ValueError, "approved scheduling fields"):
                self.plan(**kwargs, allocation_evidence=json.dumps(evidence))
            fallback.write_text(fallback.read_text().replace(new, old))

    def test_allocation_launch_is_reported_and_has_no_fallback(self):
        if "launch" not in (HARNESS / "src/rsi_harness/cluster/pbs/profile.toml").read_text():
            self.skipTest("set RSI_HARNESS_ROOT to a Harness with scheduler.launch")
        self.resize(2, 2)
        for cluster in ("pbs", "pjm"):
            with self.subTest(cluster=cluster):
                base, fallback = self.fallback(cluster, (('# launch = "allocation"', 'launch = "allocation"'),
                                                         ("[resources]", '[resources]\nnode_machine = "aarch64"')))
                plan = self.plan(cluster=fallback)
                self.assertEqual(plan["profile"]["launch"], "allocation")
                self.assertEqual(plan["profile"]["node_machine"], "aarch64")
                self.assertEqual(self.plan(cluster=cluster)["profile"]["launch"], "submit")
                base.write_bytes(fallback.read_bytes())
                fallback.write_text(fallback.read_text().replace('queue = "gpu"', 'queue = "spare"').replace(
                    'resource_group = "gpu"', 'resource_group = "spare"'))
                evidence = {"default_job_id": "7245062", "base_profile_sha256": hashlib.sha256(base.read_bytes()).hexdigest(),
                            "work_gpus": 2, "judge_gpus": 2,
                            "terminal": {"observed_at": "2026-01-01T00:00:00Z", "status": "FAILED",
                                         "reason": "node failure", "allocation_specific": True}}
                with self.assertRaisesRegex(ValueError, "submits no jobs"):
                    self.plan(cluster=fallback, base_cluster=base, scheduler_policy="allocation-fallback",
                              allocation_evidence=json.dumps(evidence))

    def test_pjm_fallback_changes_the_resource_group_with_numeric_job_evidence(self):
        self.resize(2, 2)
        base, fallback = self.fallback("pjm", (('resource_group = "gpu"', 'resource_group = "spare"'),))
        evidence = {"default_job_id": "7245062", "base_profile_sha256": hashlib.sha256(base.read_bytes()).hexdigest(),
                    "work_gpus": 2, "judge_gpus": 2, "declared_wait_seconds": 60,
                    "observations": [{"observed_at": "2026-01-01T00:00:00Z", "status": "PENDING", "reason": "QUE"},
                                     {"observed_at": "2026-01-01T00:01:00Z", "status": "PENDING", "reason": "QUE"}],
                    "inactive_confirmation": {"job_id": "7245062", "observed_at": "2026-01-01T00:02:00Z",
                                              "status": "CANCELLED", "reason": "owned job deleted"}}
        kwargs = dict(cluster=fallback, base_cluster=base, scheduler_policy="allocation-fallback")
        self.assertEqual(self.plan(**kwargs, allocation_evidence=json.dumps(evidence))["profile"]["queue_or_partition"],
                         "spare")
        with self.assertRaises(ValueError):
            self.plan(**kwargs, allocation_evidence=json.dumps({**evidence, "default_job_id": "7245062.server"}))
        fallback.write_text(fallback.read_text().replace('# resources = ["jobenv=singularity"]',
                                                         'resources = ["jobenv=singularity"]'))
        with self.assertRaisesRegex(ValueError, "approved scheduling fields"):
            self.plan(**kwargs, allocation_evidence=json.dumps(evidence))


class _BatchPublication:
    setUp = watch_tests.PublicationWatchTests.setUp
    git = watch_tests.PublicationWatchTests.git
    stop = watch_tests.PublicationWatchTests.stop
    remote_json = watch_tests.PublicationWatchTests.remote_json

    def manifest(self, build, run, adapter):
        self.info = self.root / "RUN_INFO.json"
        self.info.write_text(json.dumps({"run_id": self.run.name, "state": "completed", "adapter": adapter,
                                         "build_job_id": build, "run_job_id": run}))
        self.jobs = self.root / "jobs"
        self.jobs.mkdir(exist_ok=True)

    def invoke(self, scheduler, *, final=False):
        command = [sys.executable, str(SCRIPTS / "publish_cluster_logs.py"), "once", "--scheduler", scheduler,
                   "--repo", str(self.repo), "--run-dir", str(self.run),
                   "--remote", "origin", "--branch", "main", "--run-info", str(self.info),
                   "--status-binary", str(self.status)]
        return subprocess.run(command + (["--final"] if final else []),
                              capture_output=True, text=True, timeout=20)


class PBSPublicationTests(_BatchPublication, unittest.TestCase):
    BUILD = "96978.pbs-server"
    RUN = "96979.pbs-server"

    def scheduler_files(self, run_state, **attributes):
        self.manifest(self.BUILD, self.RUN, "pbs")
        self.write_job(self.BUILD, "F", Exit_status=0)
        self.write_job(self.RUN, run_state, **attributes)
        self.status = self.root / "qstat"
        self.status.write_text(
            f"#!{sys.executable}\nimport sys\nfrom pathlib import Path\n"
            "args = sys.argv[1:]\n"
            "plain = args[:2] == ['-x', '-f'] and len(args) == 3\n"
            "assert plain or (args[:4] == ['-x', '-f', '-F', 'json'] and len(args) == 5), args\n"
            f"path = Path({str(self.jobs)!r}) / (args[2] + '.txt' if plain else args[4])\n"
            "if not path.exists():\n"
            "    print('qstat: Unknown Job Id ' + args[-1], file=sys.stderr); sys.exit(153)\n"
            "print(path.read_text(), end='')\n")
        self.status.chmod(0o700)

    def write_job(self, job_id, state, **attributes):
        (self.jobs / job_id).write_text(json.dumps(
            {"pbs_version": "2025.2", "Jobs": {job_id: {"job_state": state, **attributes}}}))

    def invoke(self, *, final=False):
        return _BatchPublication.invoke(self, "pbs", final=final)

    def test_final_publication_needs_every_job_finished(self):
        self.scheduler_files("R")
        (self.task / "final_result.json").write_text('{"status":"completed"}')
        self.assertEqual(self.invoke().returncode, 0)
        blocked = self.invoke(final=True)
        self.assertEqual(blocked.returncode, 2, blocked)
        self.assertIn("no confirmed terminal status", blocked.stderr)
        self.write_job(self.RUN, "E")  # exiting, not finished
        self.assertEqual(self.invoke(final=True).returncode, 2)
        self.write_job(self.RUN, "F", Exit_status="-29")  # a walltime kill is still an end
        finished = self.invoke(final=True)
        self.assertEqual(finished.returncode, 0, finished)
        self.assertEqual(self.remote_json("publication.json")["phase"], "final")

    def test_an_older_job_out_of_history_counts_only_while_the_latest_is_found(self):
        self.scheduler_files("F", Exit_status=0, substate=92)
        (self.jobs / self.BUILD).unlink()
        self.assertEqual(self.invoke(final=True).returncode, 0)
        (self.jobs / self.RUN).unlink()
        blocked = self.invoke(final=True)
        self.assertEqual(blocked.returncode, 2)
        self.assertIn("is not found", blocked.stderr)

    def test_unreadable_json_falls_back_to_the_plain_listing(self):
        self.scheduler_files("F", Exit_status=0)
        # An invalid escape, as from a badly escaped variable value.
        (self.jobs / self.RUN).write_text('{"Jobs": {"%s": {"job_state": "F", "PS1": "\\[x"}}}' % self.RUN)
        plain = self.jobs / f"{self.RUN}.txt"
        for listing, expected in ((f"Job Id: {self.RUN}\n    job_state = R\n", "no confirmed terminal status"),
                                  ("Job Id: 96979.other-server\n    job_state = F\n", "no readable status")):
            plain.write_text(listing)
            blocked = self.invoke(final=True)
            self.assertEqual(blocked.returncode, 2, blocked)
            self.assertIn(expected, blocked.stderr)
        plain.write_text(f"Job Id: {self.RUN}\n    job_state = F\n    Exit_status = 0\n")
        finished = self.invoke(final=True)
        self.assertEqual(finished.returncode, 0, finished)

    def test_another_job_or_a_malformed_id_is_not_confirmed(self):
        self.scheduler_files("F", Exit_status=0)
        (self.jobs / self.RUN).write_text(json.dumps({"Jobs": {"96979.other-server": {"job_state": "F"}}}))
        blocked = self.invoke(final=True)
        self.assertEqual(blocked.returncode, 2)
        self.assertIn("no readable status", blocked.stderr)
        info = json.loads(self.info.read_text())
        info["build_job_id"] = "-x"
        self.info.write_text(json.dumps(info))
        blocked = self.invoke(final=True)
        self.assertEqual(blocked.returncode, 2)
        self.assertIn("exact cluster allocation IDs", blocked.stderr)

    def test_local_jobs_end_by_their_end_record_or_their_batch_job(self):
        # launch = "allocation": the build and run jobs ran inside batch job RUN.
        build, run = f"{self.RUN}.local-0a1b2c3d", f"{self.RUN}.local-4e5f6a7b"
        self.scheduler_files("R")
        self.manifest(build, run, "pbs")
        (self.task / "final_result.json").write_text('{"status":"completed"}')
        for phase, token in (("build", "0a1b2c3d"), ("run", "4e5f6a7b")):
            blocked = self.invoke(final=True)
            self.assertEqual(blocked.returncode, 2, blocked)
            self.assertIn("has no end record", blocked.stderr)
            directory = self.root / phase / f"rsi-{phase}-{token}"
            directory.mkdir(parents=True)
            (directory / "end").write_text("0 1700000000.000 done")
        finished = self.invoke(final=True)
        self.assertEqual(finished.returncode, 0, finished)
        # Without an end record (the batch job killed its runner), the batch job's end counts.
        (self.root / "run/rsi-run-4e5f6a7b/end").unlink()
        self.write_job(self.RUN, "F", Exit_status=271)
        self.assertEqual(self.invoke(final=True).returncode, 0)


class PJMPublicationTests(_BatchPublication, unittest.TestCase):
    BUILD = "7245061"
    RUN = "7245062"

    def scheduler_files(self):
        self.manifest(self.BUILD, self.RUN, "pjm")
        self.write_job(self.BUILD, ended="EXT 0 0 -")
        self.status = self.root / "pjstat"
        self.status.write_text(
            f"#!{sys.executable}\nimport sys\nfrom pathlib import Path\n"
            "args = sys.argv[1:]\n"
            "history = args[:2] == ['-H', 'day=31']\n"
            "if history:\n"
            "    args = args[2:]\n"
            "assert args[:3] == ['-v', '--choose', 'jid,st,ec,pc,sn'] and len(args) == 4, args\n"
            f"path = Path({str(self.jobs)!r}) / (args[3] + ('.ended' if history else '.live'))\n"
            "print(' JOB_ID     ST  EC  PC  SN')\n"
            "if path.exists():\n"
            "    print(' ' + args[3] + ' ' + path.read_text())\n")
        self.status.chmod(0o700)

    def write_job(self, job_id, *, live=None, ended=None):
        for suffix, row in (("live", live), ("ended", ended)):
            path = self.jobs / f"{job_id}.{suffix}"
            if row is None:
                path.unlink(missing_ok=True)
            else:
                path.write_text(row)

    def invoke(self, *, final=False):
        return _BatchPublication.invoke(self, "pjm", final=final)

    def test_final_publication_needs_every_job_ended_in_history(self):
        self.scheduler_files()
        self.write_job(self.RUN, live="RUN - - -")
        (self.task / "final_result.json").write_text('{"status":"completed"}')
        self.assertEqual(self.invoke().returncode, 0)
        blocked = self.invoke(final=True)
        self.assertEqual(blocked.returncode, 2, blocked)
        self.assertIn("still active", blocked.stderr)
        self.write_job(self.RUN, live="EXT 0 0 -")  # ended, not yet in history
        blocked = self.invoke(final=True)
        self.assertEqual(blocked.returncode, 2)
        self.assertIn("no confirmed terminal history", blocked.stderr)
        self.write_job(self.RUN, ended="EXT 0 11 -")  # its elapse limit is still an end
        finished = self.invoke(final=True)
        self.assertEqual(finished.returncode, 0, finished)
        self.assertEqual(self.remote_json("publication.json")["phase"], "final")

    def test_a_held_err_job_waits_for_its_history(self):
        # ERR is held in the queue, never in -H; pjdel moves it to CCL.
        self.scheduler_files()
        self.write_job(self.RUN, live="ERR - - -")
        blocked = self.invoke(final=True)
        self.assertEqual(blocked.returncode, 2, blocked)
        self.assertIn("held (ERR)", blocked.stderr)
        self.write_job(self.RUN, ended="CCL - 1 -")  # and no longer live
        finished = self.invoke(final=True)
        self.assertEqual(finished.returncode, 0, finished)

    def test_an_older_job_out_of_history_counts_only_while_the_latest_is_found(self):
        self.scheduler_files()
        self.write_job(self.RUN, ended="CCL - 1 -")
        self.write_job(self.BUILD)
        self.assertEqual(self.invoke(final=True).returncode, 0)
        self.write_job(self.RUN)
        blocked = self.invoke(final=True)
        self.assertEqual(blocked.returncode, 2)
        self.assertIn("is not found", blocked.stderr)

    def test_a_malformed_id_is_not_confirmed(self):
        self.scheduler_files()
        self.write_job(self.RUN, ended="EXT 0 0 -")
        info = json.loads(self.info.read_text())
        info["run_job_id"] = "7245062.server"
        self.info.write_text(json.dumps(info))
        blocked = self.invoke(final=True)
        self.assertEqual(blocked.returncode, 2)
        self.assertIn("exact cluster allocation IDs", blocked.stderr)

    def test_a_local_job_without_an_end_record_waits_for_its_batch_job(self):
        self.scheduler_files()
        info = json.loads(self.info.read_text())
        info["run_job_id"] = f"{self.RUN}.local-4e5f6a7b"
        self.info.write_text(json.dumps(info))
        self.write_job(self.RUN, live="RUN - - -")
        blocked = self.invoke(final=True)
        self.assertEqual(blocked.returncode, 2, blocked)
        self.assertIn(f"local job {self.RUN}.local-4e5f6a7b has no end record; PJM job {self.RUN} is still active",
                      blocked.stderr)
        self.write_job(self.RUN, ended="EXT 0 11 -")
        finished = self.invoke(final=True)
        self.assertEqual(finished.returncode, 0, finished)


if __name__ == "__main__":
    unittest.main()
