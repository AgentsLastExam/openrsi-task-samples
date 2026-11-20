from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import contextlib
import errno
import io
import json
from pathlib import Path
import threading
import unittest
from unittest import mock

from tests import test_publish_run_logs as fixtures


class PublicationRepackTests(unittest.TestCase):
    # Reuse the real local repositories without collecting the fixture's tests again.
    setUp = fixtures.PublishRunLogsTests.setUp
    git = fixtures.PublishRunLogsTests.git
    write = fixtures.PublishRunLogsTests.write
    publisher = fixtures.PublishRunLogsTests.publisher
    remote_head = fixtures.PublishRunLogsTests.remote_head
    remote_bytes = fixtures.PublishRunLogsTests.remote_bytes
    remote_json = fixtures.PublishRunLogsTests.remote_json

    def second_publisher(self, *, branch="main"):
        run = self.repo / "logs/runs/run456"
        task = run / "task-x"
        task.mkdir(parents=True)
        (task / "agent_output.txt").write_text("second run evidence\n")
        return self.tool.Publisher(
            self.repo, run, "publish", branch,
            state_dir=self.root / "second-state", chunk_size=1024,
        )

    def state(self, publisher):
        return json.loads((publisher.state_dir / "state.json").read_text())

    def test_active_writer_defers_final_repack_until_a_later_final_retry(self):
        self.write("agent_output.txt", "finished first run\n")
        first = self.publisher(chunk_size=1024)
        # A second branch keeps the test about cache locking, not push races.
        self.git(self.repo, "push", "--quiet", "publish", "main:other")
        writer = self.second_publisher(branch="other")
        self.assertEqual(first.git_dir, writer.git_dir)
        hashed, release = threading.Event(), threading.Event()
        original = self.tool._git
        writer_blob = []

        def pause_after_hash(cwd, *args, **kwargs):
            result = original(cwd, *args, **kwargs)
            if (args[0] == "hash-object" and not hashed.is_set()
                    and writer.state_dir in Path(args[-1]).parents
                    and Path(args[-1]).name == "agent_output.txt"):
                writer_blob.append(result.stdout.decode().strip())
                hashed.set()
                if not release.wait(timeout=15):
                    raise AssertionError("test did not release the paused cache writer")
            return result

        with mock.patch.object(self.tool, "_git", side_effect=pause_after_hash):
            with ThreadPoolExecutor(max_workers=2) as executor:
                writing = executor.submit(writer.publish)
                try:
                    self.assertTrue(hashed.wait(timeout=5), "writer never produced its blob")
                    packs_before = set((first.git_dir / "objects/pack").glob("*.pack"))
                    finishing = executor.submit(first.publish, final=True)
                    result = finishing.result(timeout=5)
                    self.assertEqual(result["status"], "uploaded")
                    self.assertTrue(result["final"])
                    self.assertTrue(result.get("warning"), "busy cache maintenance must be reported")
                    self.assertEqual(
                        set((first.git_dir / "objects/pack").glob("*.pack")), packs_before,
                        "repack must not run while another publisher has uncommitted objects",
                    )
                    self.assertNotEqual(self.state(first).get("compacted_commit"), result["commit"])
                    self.assertEqual(self.remote_head(), result["commit"])
                finally:
                    release.set()
                self.assertEqual(writing.result(timeout=10)["status"], "uploaded")

        retried = self.publisher(chunk_size=1024).publish(final=True)
        self.assertEqual(retried["status"], "unchanged")
        self.assertNotIn("warning", retried)
        self.assertEqual(self.state(first).get("compacted_commit"), result["commit"])
        self.assertTrue(list((first.git_dir / "objects/pack").glob("*.pack")))
        self.assertEqual(self.git(first.git_dir, "cat-file", "blob", writer_blob[0]).stdout,
                         "second run evidence\n")
        self.assertEqual(self.git(self.remote, "show", "other:logs/runs/run456/task-x/agent_output.txt").stdout,
                         "second run evidence\n")

    def assert_failed_repack_can_retry(self, *, timeout):
        self.write("agent_output.txt", "completed evidence\n")
        self.write("final_result.json", '{"status":"completed"}\n')
        publisher = self.publisher(chunk_size=1024)
        original = self.tool._git

        def fail_only_repack(cwd, *args, **kwargs):
            if args[0] == "repack":
                reason = "timed out" if timeout else "failed (exit 1)"
                raise self.tool.PublicationError(f"git repack {reason}")
            return original(cwd, *args, **kwargs)

        with mock.patch.object(self.tool, "_git", side_effect=fail_only_repack):
            result = publisher.publish(final=True)

        self.assertEqual(result["status"], "uploaded")
        self.assertTrue(result["final"])
        self.assertEqual(self.remote_head(), result["commit"])
        self.assertEqual(self.remote_json("logs/runs/run123/publication.json")["phase"], "final")
        self.assertTrue(result.get("warning"), "failed maintenance must not silently look complete")
        state = self.state(publisher)
        self.assertTrue(state["final"])
        self.assertEqual(state["last_commit"], result["commit"])
        self.assertNotIn("pending_commit", state)
        self.assertNotEqual(state.get("compacted_commit"), result["commit"])
        attempt = json.loads((publisher.state_dir / "last-attempt.json").read_text())
        self.assertEqual(attempt["status"], "uploaded")
        self.assertEqual(attempt["warning"], result["warning"])

        retried = self.publisher(chunk_size=1024).publish(final=True)
        self.assertEqual(retried["status"], "unchanged")
        self.assertTrue(retried["final"])
        self.assertNotIn("warning", retried)
        self.assertEqual(retried["commit"], result["commit"])
        self.assertEqual(self.state(publisher).get("compacted_commit"), result["commit"])
        self.assertTrue(list((publisher.git_dir / "objects/pack").glob("*.pack")))
        self.assertEqual(self.remote_head(), result["commit"])
        attempt = json.loads((publisher.state_dir / "last-attempt.json").read_text())
        self.assertNotIn("warning", attempt)

    def test_repack_failure_keeps_confirmed_final_success_and_is_retryable(self):
        self.assert_failed_repack_can_retry(timeout=False)

    def test_repack_timeout_keeps_confirmed_final_success_and_is_retryable(self):
        self.assert_failed_repack_can_retry(timeout=True)

    def test_watch_keeps_final_success_when_disk_fills_after_repack_failure(self):
        self.write("agent_output.txt", "completed evidence\n")
        self.write("final_result.json", '{"status":"completed"}\n')
        publisher = self.publisher(chunk_size=1024)
        original_git, original_write = self.tool._git, self.tool._json_write
        repack_failed = False

        def fail_repack(cwd, *args, **kwargs):
            nonlocal repack_failed
            if args[0] == "repack":
                repack_failed = True
                raise self.tool.PublicationError("git repack failed (exit 1)")
            return original_git(cwd, *args, **kwargs)

        def write_until_disk_full(path, value):
            if repack_failed:
                raise OSError(errno.ENOSPC, "No space left on device")
            return original_write(path, value)

        output = io.StringIO()
        with mock.patch.object(self.tool, "_git", side_effect=fail_repack), \
                mock.patch.object(self.tool, "_json_write", side_effect=write_until_disk_full), \
                mock.patch.object(self.tool, "_process_identity", side_effect=["start", None]), \
                mock.patch.object(self.tool.signal, "signal"), \
                contextlib.redirect_stdout(output):
            exit_code = self.tool._watch(publisher, 12345, 1800)

        self.assertEqual(exit_code, 0)
        result = json.loads(output.getvalue().splitlines()[-1])
        self.assertEqual(result["status"], "uploaded")
        self.assertTrue(result["final"])
        self.assertTrue(result.get("warning"))
        self.assertEqual(self.remote_head(), result["commit"])
        self.assertEqual(self.remote_json("logs/runs/run123/publication.json")["phase"], "final")
        self.assertEqual(self.remote_bytes("logs/runs/run123/task-x/agent_output.txt"), b"completed evidence\n")
        state = self.state(publisher)
        self.assertTrue(state["final"])
        self.assertEqual(state["last_commit"], result["commit"])
        self.assertNotIn("pending_commit", state)
        self.assertNotEqual(
            self.git(publisher.git_dir, "show-ref", "--verify", "--quiet",
                     f"{publisher.refs}/pending", check=False).returncode,
            0,
        )

    def test_final_repack_preserves_history_pending_commits_and_unreachable_objects(self):
        source = self.write("agent_output.txt", "first snapshot\n")
        publisher = self.publisher(chunk_size=1024)
        initial = publisher.publish()
        second = self.second_publisher()
        hook = self.remote / "hooks/pre-receive"
        hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)
        with self.assertRaises(self.tool.PublicationError):
            second.publish()
        pending = self.state(second)["pending_commit"]
        hook.unlink()

        cache = publisher.git_dir
        packed = self.tool._git(cache, "hash-object", "-w", "--stdin", data=b"unreachable packed evidence\n").stdout.decode().strip()
        self.git(cache, "update-ref", "refs/test/temporarily-reachable", packed)
        self.git(cache, "repack", "-a", "-d")
        self.git(cache, "update-ref", "-d", "refs/test/temporarily-reachable")
        self.assertFalse((cache / "objects" / packed[:2] / packed[2:]).exists())
        loose = self.tool._git(cache, "hash-object", "-w", "--stdin", data=b"unreachable loose evidence\n").stdout.decode().strip()
        self.assertTrue((cache / "objects" / loose[:2] / loose[2:]).is_file())
        objects_before = set(self.git(cache, "cat-file", "--batch-all-objects", "--batch-check=%(objectname)").stdout.splitlines())
        source.write_text("final snapshot\n")

        result = publisher.publish(final=True)

        self.assertEqual(result["status"], "uploaded")
        self.assertNotIn("warning", result)
        self.assertEqual(self.state(publisher).get("compacted_commit"), result["commit"])
        objects_after = set(self.git(cache, "cat-file", "--batch-all-objects", "--batch-check=%(objectname)").stdout.splitlines())
        self.assertLessEqual(objects_before, objects_after, "compaction must preserve every existing object")
        self.assertEqual(self.git(cache, "cat-file", "blob", packed).stdout, "unreachable packed evidence\n")
        self.assertEqual(self.git(cache, "cat-file", "blob", loose).stdout, "unreachable loose evidence\n")
        self.assertEqual(self.git(cache, "rev-parse", f"{second.refs}/pending").stdout.strip(), pending)
        self.git(cache, "merge-base", "--is-ancestor", initial["commit"], result["commit"])
        self.git(cache, "fsck", "--full", "--no-reflogs", "--no-dangling")
        self.assertEqual(second.publish()["status"], "uploaded")
        self.assertEqual(self.remote_bytes("logs/runs/run456/task-x/agent_output.txt"), b"second run evidence\n")
        self.assertEqual(self.remote_bytes("logs/runs/run123/task-x/agent_output.txt"), b"final snapshot\n")


if __name__ == "__main__":
    unittest.main()
