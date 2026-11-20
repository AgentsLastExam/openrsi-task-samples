from __future__ import annotations

import json
import fcntl
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest import mock


SCRIPT = Path(__file__).resolve().parents[1] / ".agents/skills/rsi-task-runner/scripts/publish_run_logs.py"


class PublicationWatchTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue(SCRIPT.is_file(), "periodic run-log publisher is not implemented")
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.repo = self.root / "task"
        self.repo.mkdir()
        self.remote = self.root / "remote.git"
        self.git(self.root, "init", "--bare", str(self.remote))
        self.git(self.repo, "init", "-b", "main")
        self.git(self.repo, "config", "user.name", "Publication Test")
        self.git(self.repo, "config", "user.email", "test@example.invalid")
        (self.repo / "task.txt").write_text("task\n")
        self.git(self.repo, "add", "task.txt")
        self.git(self.repo, "commit", "-m", "initial")
        self.git(self.repo, "remote", "add", "origin", str(self.remote))
        self.git(self.repo, "push", "origin", "main")
        self.run = self.repo / "logs/runs/watch-run"
        self.task = self.run / "test-task"
        self.task.mkdir(parents=True)
        (self.task / "agent_output.txt").write_text("first line\n")

    def git(self, cwd, *args, check=True):
        return subprocess.run(["git", *args], cwd=cwd, check=check,
                              capture_output=True, text=True)

    def command(self, mode, *, remote="origin", branch="main", run_dir=None):
        return [sys.executable, str(SCRIPT), mode, "--repo", str(self.repo),
                "--run-dir", str(run_dir or self.run), "--remote", remote,
                "--branch", branch]

    def stop(self, process):
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)

    def remote_json(self, name):
        result = self.git(self.remote, "show", f"main:logs/runs/watch-run/{name}", check=False)
        return json.loads(result.stdout) if result.returncode == 0 else None

    def test_preflight_succeeds_before_run_artifacts_exist_without_changes(self):
        prospective_run = self.repo / "logs/runs/not-started-yet"
        state = self.repo / ".rsi-harness/log-publication/not-started-yet"
        remote_before = self.git(self.remote, "rev-parse", "main").stdout
        local_before = self.git(self.repo, "rev-parse", "HEAD").stdout
        status_before = self.git(self.repo, "status", "--porcelain=v1").stdout
        git_entries_before = {
            path.relative_to(self.repo) for path in (self.repo / ".git").rglob("*")
        }

        result = subprocess.run(self.command("preflight", run_dir=prospective_run),
                                capture_output=True, text=True, timeout=3)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(prospective_run.exists())
        self.assertFalse(state.exists())
        self.assertEqual(self.git(self.remote, "rev-parse", "main").stdout, remote_before)
        self.assertEqual(self.git(self.repo, "rev-parse", "HEAD").stdout, local_before)
        self.assertEqual(self.git(self.repo, "status", "--porcelain=v1").stdout,
                         status_before)
        self.assertEqual(
            {path.relative_to(self.repo) for path in (self.repo / ".git").rglob("*")},
            git_entries_before,
        )

    def test_watch_rejects_missing_remote_branch_before_initial_timer(self):
        branch = "publication-target"
        state = self.repo / ".rsi-harness/log-publication/watch-run"
        started = time.monotonic()

        result = subprocess.run(
            self.command("watch", branch=branch) + ["--pid", str(os.getpid())],
            capture_output=True, text=True, timeout=3,
        )

        self.assertLess(time.monotonic() - started, 3)
        self.assertEqual(result.returncode, 2, result)
        message = result.stderr.lower()
        self.assertIn(branch, message)
        self.assertIn("origin", message)
        self.assertIn("does not exist", message)
        self.assertIn("select an existing", message)
        self.assertIn("explicitly create", message)
        self.assertFalse(state.exists())

    def test_once_rejects_missing_remote_branch_before_snapshot_state(self):
        branch = "publication-target"
        state = self.repo / ".rsi-harness/log-publication/watch-run"
        remote_before = self.git(self.remote, "rev-parse", "main").stdout

        result = subprocess.run(self.command("once", branch=branch),
                                capture_output=True, text=True, timeout=3)

        self.assertEqual(result.returncode, 2, result)
        message = result.stderr.lower()
        self.assertIn(branch, message)
        self.assertIn("origin", message)
        self.assertIn("does not exist", message)
        self.assertIn("select an existing", message)
        self.assertIn("explicitly create", message)
        self.assertFalse(state.exists())
        self.assertEqual(self.git(self.remote, "rev-parse", "main").stdout, remote_before)

    def test_unreachable_remote_is_not_reported_as_a_missing_branch(self):
        unreachable = self.root / "credential-marker-unreachable.git"
        self.git(self.repo, "remote", "add", "offline", str(unreachable))

        result = subprocess.run(self.command("preflight", remote="offline"),
                                capture_output=True, text=True, timeout=3)

        self.assertEqual(result.returncode, 2, result)
        message = (result.stdout + result.stderr).lower()
        self.assertRegex(message, r"access|authentication|network|connect")
        self.assertNotIn("does not exist", message)
        self.assertNotIn("credential-marker", message)
        self.assertNotIn("fatal:", message)

    def test_periodic_upload_occurs_while_harness_alive_then_final_flush(self):
        # A final-result file can precede process teardown: it must not stop the timer.
        gate = self.root / "finish-harness"
        code = (
            "import pathlib,sys,time,json; "
            "task=pathlib.Path(sys.argv[1]); gate=pathlib.Path(sys.argv[2]); "
            "(task/'final_result.json').write_text(json.dumps({'status':'no_valid_submission'})); "
            "\nwhile not gate.exists(): time.sleep(.02)\n"
            "(task/'agent_output.txt').open('a').write('last line\\n')\n"
        )
        worker = subprocess.Popen([sys.executable, "-c", code, str(self.task), str(gate)])
        self.addCleanup(self.stop, worker)
        watcher = subprocess.Popen(self.command("watch") + ["--pid", str(worker.pid),
                                   "--interval-seconds", "0.1"],
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(self.stop, watcher)
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            metadata = self.remote_json("publication.json")
            if metadata:
                break
            if watcher.poll() is not None:
                self.fail(f"watcher exited early: {watcher.communicate()}")
            time.sleep(.05)
        else:
            self.fail("no remote snapshot while Harness was running")
        self.assertEqual(metadata["phase"], "running")
        self.assertIsNone(worker.poll())
        self.assertIsNone(watcher.poll())
        gate.touch()
        worker.wait(timeout=5)
        stdout, stderr = watcher.communicate(timeout=20)
        self.assertEqual(watcher.returncode, 0, (stdout, stderr))
        self.assertEqual(self.remote_json("publication.json")["phase"], "final")
        final = self.remote_json("test-task/final_result.json")
        self.assertEqual(final["status"], "no_valid_submission")
        trajectory = self.git(self.remote, "show", "main:logs/runs/watch-run/test-task/agent_output.txt")
        self.assertEqual(trajectory.stdout, "first line\nlast line\n")

    def test_invalid_interval_refuses_without_publishing(self):
        before = self.git(self.remote, "rev-parse", "main").stdout
        for value in ("0", "-1", "nan", "inf"):
            with self.subTest(value=value):
                result = subprocess.run(self.command("watch") + ["--pid", str(os.getpid()),
                                        "--interval-seconds", value],
                                        capture_output=True, text=True, timeout=5)
                self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.git(self.remote, "rev-parse", "main").stdout, before)

    def test_duplicate_watcher_refuses_while_an_existing_watcher_owns_the_run(self):
        state = self.repo / ".rsi-harness/log-publication/watch-run"
        state.mkdir(parents=True)
        with (state / "watch.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            watcher = subprocess.Popen(self.command("watch") + ["--pid", str(os.getpid())],
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            self.addCleanup(self.stop, watcher)
            try:
                stdout, stderr = watcher.communicate(timeout=3)
            except subprocess.TimeoutExpired:
                self.fail("duplicate watcher did not reject the existing run lock")
            self.assertNotEqual(watcher.returncode, 0, (stdout, stderr))
            self.assertIn("another publisher", stderr)

    def test_once_final_retry_refreshes_durable_publication_status(self):
        state = self.repo / ".rsi-harness/log-publication/watch-run"
        state.mkdir(parents=True)
        (state / "last-attempt.json").write_text(json.dumps({"status": "blocked", "final": True}))
        result = subprocess.run(self.command("once") + ["--final"],
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        output = json.loads(result.stdout)
        durable = json.loads((state / "last-attempt.json").read_text())
        self.assertEqual(durable["status"], "uploaded")
        self.assertEqual(durable["commit"], output["commit"])
        self.assertTrue(durable["final"])

    def test_periodic_deadlines_do_not_drift_by_each_upload_duration(self):
        from tests.test_publish_run_logs import load_script

        tool = load_script("publication_timer_test", SCRIPT)
        publisher = tool.Publisher(self.repo, self.run, "origin", "main")
        (self.task / "final_result.json").write_text('{"status":"completed"}')
        now, starts = [0.0], []

        def sleep(seconds):
            now[0] += seconds

        def upload(final=False):
            if not final:
                starts.append(now[0])
            now[0] += 3  # Transport latency consumes wall time, not the next interval.
            return {"status": "uploaded", "commit": "fake-transport", "final": final}

        clock = SimpleNamespace(monotonic=lambda: now[0], time=lambda: now[0], sleep=sleep)
        with mock.patch.object(tool, "time", clock), \
                mock.patch.object(tool, "_process_identity", side_effect=lambda pid: "start" if now[0] < 24 else None), \
                mock.patch.object(publisher, "publish", side_effect=upload), \
                mock.patch.object(tool.signal, "signal"), \
                mock.patch("builtins.print"):
            result = tool.watch(publisher, 12345, 10)
        self.assertEqual(result, 0)
        self.assertEqual(starts, [10, 20])


if __name__ == "__main__":
    unittest.main()
