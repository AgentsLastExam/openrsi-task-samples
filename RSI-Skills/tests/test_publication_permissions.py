from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import unittest

from tests import test_publish_run_logs as fixtures


class PublicationPermissionTests(unittest.TestCase):
    def setUp(self):
        self.case = fixtures.PublishRunLogsTests()
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)

    @unittest.skipIf(os.geteuid() == 0, "root bypasses owner-mode read restrictions")
    def test_unreadable_reward_requests_matching_privileges_without_skipping_it(self):
        case = self.case
        case.write("agent_output.txt", "running\n")
        reward = case.write("verifier/agent-1/reward.json", '{"reward": 0.4}\n')
        before = case.remote_head()
        reward.parent.chmod(0)
        try:
            with self.assertRaises(case.tool.PublicationError) as raised:
                case.publisher().publish()
            self.assertIn("permissions", str(raised.exception))
            self.assertIn("root", str(raised.exception))
            self.assertIn("sudo", str(raised.exception))
            self.assertEqual(case.remote_head(), before)
            self.assertEqual(stat.S_IMODE(reward.parent.stat().st_mode), 0)
            self.assertEqual(json.loads((case.state_dir / "last-attempt.json").read_text())["status"],
                             "blocked")
        finally:
            reward.parent.chmod(0o700)

    @unittest.skipUnless(os.geteuid() == 0, "requires root; also run in an isolated root container")
    def test_root_publishes_root_only_reward_from_a_user_owned_repository(self):
        case = self.case
        case.write("agent_output.txt", "finished\n")
        reward = case.write("verifier/agent-1/reward.json", '{"reward": 0.4}\n')
        scratch = case.write("verifier/agent-1/scratch.txt", "must stay private\n")
        before_head = case.git(case.repo, "rev-parse", "HEAD").stdout
        operator_uid = operator_gid = 65534
        # Model a user-owned checkout and a sudo Harness's private verifier round.
        for path in (case.root, *case.root.rglob("*")):
            os.chown(path, operator_uid, operator_gid)
        for path in (reward.parent, reward, scratch):
            os.chown(path, 0, 0)
        reward.parent.chmod(0o700)
        reward.chmod(0o600)
        before_mode = reward.parent.stat().st_mode
        environment = {**os.environ, "SUDO_UID": str(operator_uid)}
        command = [sys.executable, str(fixtures.SCRIPT), "once", "--final",
                   "--repo", str(case.repo), "--run-dir", str(case.run_dir),
                   "--remote", "publish", "--branch", "main",
                   "--state-dir", str(case.state_dir)]
        blocked = subprocess.run(command, env=environment, user=operator_uid,
                                 group=operator_gid, extra_groups=[],
                                 capture_output=True, text=True, timeout=15)
        self.assertEqual(blocked.returncode, 2, blocked.stderr)
        self.assertIn("permissions", blocked.stderr)
        uploaded = subprocess.run(command, env=environment, capture_output=True,
                                  text=True, timeout=15)
        self.assertEqual(uploaded.returncode, 0, uploaded.stderr)
        self.assertEqual(json.loads(uploaded.stdout)["status"], "uploaded")
        shown = subprocess.run(["git", "show", "main:logs/runs/run123/task-x/verifier/agent-1/reward.json"],
                               cwd=case.remote, env=environment, capture_output=True, check=True)
        self.assertEqual(shown.stdout, b'{"reward": 0.4}\n')
        paths = subprocess.run(["git", "ls-tree", "-r", "--name-only", "main"],
                               cwd=case.remote, env=environment, capture_output=True, check=True)
        self.assertNotIn(b"scratch.txt", paths.stdout)
        self.assertEqual(reward.parent.stat().st_mode, before_mode)
        self.assertEqual(reward.stat().st_uid, 0)
        # The publisher must not chown/chmod logs or alter the checkout's HEAD.
        after_head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=case.repo,
                                    env=environment, capture_output=True, text=True, check=True)
        self.assertEqual(after_head.stdout, before_head)


if __name__ == "__main__":
    unittest.main()
