from __future__ import annotations

import contextlib
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / ".agents/skills/rsi-task-runner/scripts"
SCRIPT = SCRIPTS / "publish_run_logs.py"
SPLITTER = SCRIPTS / "split_run_log.py"
MIB = 1024 * 1024


def load_script(name: str, path: Path, import_dir: Path | None = None):
    directory = import_dir or path.parent
    sys.path.insert(0, str(directory))
    try:
        spec = importlib.util.spec_from_file_location(name, path)
        if spec is None or spec.loader is None:
            raise AssertionError(f"cannot import {path}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        try:
            spec.loader.exec_module(module)
        finally:
            sys.modules.pop(name, None)
        return module
    finally:
        sys.path.remove(str(directory))


class PublishRunLogsTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue(SCRIPT.is_file(), "run-log publisher is not implemented")
        self.tool = load_script("publish_run_logs_under_test", SCRIPT, SCRIPTS)
        self.splitter = load_script("split_run_log_for_publish_test", SPLITTER, SCRIPTS)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.repo = self.root / "task-repo"
        self.remote = self.root / "published.git"
        self.git(self.root, "init", "--quiet", "--bare", str(self.remote))
        self.repo.mkdir()
        self.git(self.repo, "init", "--quiet", "-b", "main")
        self.git(self.repo, "config", "user.name", "Publication Test")
        self.git(self.repo, "config", "user.email", "publication@example.invalid")
        (self.repo / "README.md").write_text("initial\n")
        self.git(self.repo, "add", "README.md")
        self.git(self.repo, "commit", "--quiet", "-m", "initial")
        self.git(self.repo, "remote", "add", "publish", str(self.remote))
        self.git(self.repo, "push", "--quiet", "-u", "publish", "main")
        self.run_dir = self.repo / "logs/runs/run123"
        self.task_dir = self.run_dir / "task-x"
        self.task_dir.mkdir(parents=True)
        self.state_dir = self.root / "publisher-state"

    def git(self, cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
        result = subprocess.run(
            ["git", *args], cwd=cwd, text=True, capture_output=True, check=False,
        )
        if check and result.returncode:
            self.fail(
                f"git {' '.join(args)} failed ({result.returncode})\n"
                f"stdout: {result.stdout}\nstderr: {result.stderr}"
            )
        return result

    def write(self, relative: str, data: str | bytes) -> Path:
        path = self.task_dir / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(data, bytes):
            path.write_bytes(data)
        else:
            path.write_text(data)
        return path

    def publisher(self, *, chunk_size: int | None = 32):
        kwargs = {"state_dir": self.state_dir}
        if chunk_size is not None:
            kwargs["chunk_size"] = chunk_size
        return self.tool.Publisher(
            self.repo, self.run_dir, "publish", "main", **kwargs,
        )

    def remote_head(self) -> str:
        return self.git(self.remote, "rev-parse", "refs/heads/main").stdout.strip()

    def remote_paths(self) -> set[str]:
        output = self.git(
            self.remote, "ls-tree", "-r", "--name-only", "refs/heads/main",
        ).stdout
        return set(output.splitlines())

    def remote_bytes(self, relative: str) -> bytes:
        result = subprocess.run(
            ["git", "show", f"refs/heads/main:{relative}"],
            cwd=self.remote, capture_output=True, check=False,
        )
        if result.returncode:
            self.fail(f"missing remote path {relative}: {result.stderr.decode(errors='replace')}")
        return result.stdout

    def remote_json(self, relative: str) -> dict:
        return json.loads(self.remote_bytes(relative))

    def remote_blob(self, relative: str) -> tuple[str, int]:
        oid = self.git(
            self.remote, "rev-parse", f"refs/heads/main:{relative}",
        ).stdout.strip()
        size = int(self.git(self.remote, "cat-file", "-s", oid).stdout)
        return oid, size

    def clone_remote(self, name: str) -> Path:
        clone = self.root / name
        self.git(self.root, "clone", "--quiet", "--branch", "main", str(self.remote), str(clone))
        self.git(clone, "config", "user.name", "Remote Writer")
        self.git(clone, "config", "user.email", "remote@example.invalid")
        return clone

    def restore_remote_parts(self, relative: str, output_name: str) -> bytes:
        return self.restore_remote_to_path(relative, output_name).read_bytes()

    def restore_remote_to_path(self, relative: str, output_name: str) -> Path:
        clone = self.clone_remote(f"restore-{output_name}")
        output = self.root / output_name
        self.splitter.restore_log(clone / relative, output)
        return output

    def test_curates_artifacts_without_touching_worktree_and_second_publish_is_unchanged(self):
        expected = {
            "agent_output.txt": b"agent output\n",
            "agent_prompt.md": b"# Prompt\n",
            "run_agent.log": b"running\n",
            "started_at": b"2026-09-22T00:00:00Z\n",
            "run-plan.json": b'{"rounds": 2}\n',
            "evolve_state.json": b'{"round": 1}\n',
            "engine_error.json": b'{"error": "worker stopped"}\n',
            "feedback/reviewer.log": b"use a smaller diff\n",
            "submissions/round-1/report.json": b'{"score": 0.4}\n',
            "submissions/round-1/test_output.txt": b"1 passed\n",
            "verifier/agent-1/reward.json": b'{"reward": 0.4}\n',
        }
        for path, data in expected.items():
            self.write(path, data)
        self.write("verifier/agent-1/scratch.txt", "private verifier scratch\n")
        self.write(".publisher.tmp", "temporary\n")
        self.write("feedback/notes.txt", "not a feedback log\n")
        self.write("submissions/round-1/debug.txt", "not curated\n")
        self.write("checkpoints/model.bin", b"checkpoint")
        other = self.repo / "logs/runs/other-run/task-y/agent_output.txt"
        other.parent.mkdir(parents=True)
        other.write_text("other run\n")

        (self.repo / "local-only.txt").write_text("unpushed commit\n")
        self.git(self.repo, "add", "local-only.txt")
        self.git(self.repo, "commit", "--quiet", "-m", "local only")
        (self.repo / "staged.txt").write_text("staged\n")
        self.git(self.repo, "add", "staged.txt")
        (self.repo / "README.md").write_text("unstaged change\n")
        (self.repo / "untracked.txt").write_text("untracked\n")
        head_before = self.git(self.repo, "rev-parse", "HEAD").stdout
        status_before = self.git(self.repo, "status", "--porcelain=v1").stdout

        first = self.publisher().publish()

        self.assertEqual(first["status"], "uploaded")
        self.assertEqual(first["commit"], self.remote_head())
        prefix = "logs/runs/run123/task-x/"
        for relative, data in expected.items():
            self.assertEqual(self.remote_bytes(prefix + relative), data)
        paths = self.remote_paths()
        for excluded in (
            prefix + "verifier/agent-1/scratch.txt",
            prefix + ".publisher.tmp",
            prefix + "feedback/notes.txt",
            prefix + "submissions/round-1/debug.txt",
            prefix + "checkpoints/model.bin",
            "logs/runs/other-run/task-y/agent_output.txt",
            "local-only.txt", "staged.txt", "untracked.txt",
        ):
            self.assertNotIn(excluded, paths)
        self.assertEqual(
            self.remote_json("logs/runs/run123/publication.json")["phase"], "running",
        )
        self.assertEqual(self.git(self.repo, "rev-parse", "HEAD").stdout, head_before)
        self.assertEqual(self.git(self.repo, "status", "--porcelain=v1").stdout, status_before)
        self.assertFalse((self.run_dir / "publication.json").exists())

        remote_before = self.remote_head()
        count_before = self.git(self.remote, "rev-list", "--count", "main").stdout
        second = self.publisher().publish()
        self.assertEqual(second["status"], "unchanged")
        self.assertEqual(second["commit"], remote_before)
        self.assertEqual(self.remote_head(), remote_before)
        self.assertEqual(self.git(self.remote, "rev-list", "--count", "main").stdout, count_before)

    def test_growth_switches_to_parts_roundtrips_and_reuses_complete_chunk_blobs(self):
        source = self.write("agent_output.txt", b"abcdefg")
        local_parts = self.task_dir / "agent_output.txt.parts"
        local_parts.mkdir()
        sentinel = local_parts / "do-not-touch"
        sentinel.write_bytes(b"local preexisting parts")
        publisher = self.publisher(chunk_size=8)
        initial_stat = (source.stat().st_ino, source.stat().st_mtime_ns, source.read_bytes())

        publisher.publish()
        remote_source = "logs/runs/run123/task-x/agent_output.txt"
        self.assertEqual(self.remote_bytes(remote_source), b"abcdefg")
        self.assertEqual(
            (source.stat().st_ino, source.stat().st_mtime_ns, source.read_bytes()), initial_stat,
        )
        self.assertEqual(list(local_parts.iterdir()), [sentinel])

        grown = b"abcdefghABCDEFGH12"
        source.write_bytes(grown)
        before = (source.stat().st_ino, source.stat().st_mtime_ns, source.read_bytes())
        publisher.publish()
        parts = remote_source + ".parts"
        self.assertNotIn(remote_source, self.remote_paths())
        self.assertEqual(self.restore_remote_parts(parts, "restored-18.log"), grown)
        first_oid = self.remote_blob(parts + "/part-000001.bin")[0]
        second_oid = self.remote_blob(parts + "/part-000002.bin")[0]
        manifest = self.remote_json(parts + "/manifest.json")
        self.assertEqual([entry["size"] for entry in manifest["parts"]], [8, 8, 2])
        for entry in manifest["parts"]:
            self.assertLessEqual(self.remote_blob(parts + "/" + entry["file"])[1], 8)
        self.assertEqual(
            (source.stat().st_ino, source.stat().st_mtime_ns, source.read_bytes()), before,
        )

        later = grown + b"34567"
        source.write_bytes(later)
        expected_stat = (source.stat().st_ino, source.stat().st_mtime_ns, source.read_bytes())
        publisher.publish()
        self.assertEqual(self.restore_remote_parts(parts, "restored-23.log"), later)
        self.assertEqual(self.remote_blob(parts + "/part-000001.bin")[0], first_oid)
        self.assertEqual(self.remote_blob(parts + "/part-000002.bin")[0], second_oid)
        self.assertEqual((source.stat().st_ino, source.stat().st_mtime_ns, source.read_bytes()), expected_stat)
        self.assertEqual(list(local_parts.iterdir()), [sentinel])
        self.assertEqual(sentinel.read_bytes(), b"local preexisting parts")
        self.assertNotEqual(before[2], source.read_bytes())

    def test_default_chunks_a_sparse_file_over_one_hundred_mib_at_eighty_mib(self):
        source = self.write("run_agent.log", b"")
        with source.open("wb") as stream:
            stream.truncate(100 * MIB + 17)
        with source.open("rb") as stream:
            expected_hash = hashlib.file_digest(stream, "sha256").hexdigest()

        result = self.publisher(chunk_size=None).publish()

        self.assertEqual(result["status"], "uploaded")
        relative = "logs/runs/run123/task-x/run_agent.log"
        self.assertNotIn(relative, self.remote_paths())
        parts = relative + ".parts"
        manifest = self.remote_json(parts + "/manifest.json")
        self.assertEqual([part["size"] for part in manifest["parts"]], [80 * MIB, 20 * MIB + 17])
        for part in manifest["parts"]:
            self.assertLessEqual(self.remote_blob(parts + "/" + part["file"])[1], 80 * MIB)
        restored = self.restore_remote_to_path(parts, "restored-large.log")
        with restored.open("rb") as stream:
            self.assertEqual(hashlib.file_digest(stream, "sha256").hexdigest(), expected_hash)
        self.assertEqual(source.stat().st_size, 100 * MIB + 17)

    def test_rejected_push_can_retry_after_an_unrelated_remote_advance(self):
        self.write("agent_output.txt", "retry me\n")
        reject_marker = self.remote / "reject-once"
        reject_marker.write_text("reject")
        hook = self.remote / "hooks/pre-receive"
        hook.write_text(
            "#!/bin/sh\n"
            f"if test -f '{reject_marker}'; then\n"
            f"  rm -f '{reject_marker}'\n"
            "  echo 'intentional publication rejection' >&2\n"
            "  exit 1\n"
            "fi\n"
        )
        hook.chmod(0o755)
        initial = self.remote_head()
        publisher = self.publisher()

        with self.assertRaises(self.tool.PublicationError):
            publisher.publish()
        self.assertEqual(self.remote_head(), initial)

        external = self.clone_remote("external-advance")
        (external / "remote-note.txt").write_text("preserve me\n")
        self.git(external, "add", "remote-note.txt")
        self.git(external, "commit", "--quiet", "-m", "unrelated remote advance")
        self.git(external, "push", "--quiet", "origin", "main")

        result = self.publisher().publish()
        self.assertEqual(result["status"], "uploaded")
        self.assertEqual(self.remote_bytes("remote-note.txt"), b"preserve me\n")
        self.assertEqual(
            self.remote_bytes("logs/runs/run123/task-x/agent_output.txt"), b"retry me\n",
        )

    def test_same_run_remote_change_after_own_publish_is_a_conflict(self):
        source = self.write("agent_output.txt", "publisher version one\n")
        publisher = self.publisher()
        publisher.publish()
        external = self.clone_remote("same-run-writer")
        remote_artifact = external / "logs/runs/run123/task-x/agent_output.txt"
        remote_artifact.write_text("external version\n")
        self.git(external, "add", str(remote_artifact.relative_to(external)))
        self.git(external, "commit", "--quiet", "-m", "external same-run update")
        self.git(external, "push", "--quiet", "origin", "main")
        external_head = self.remote_head()
        source.write_text("publisher version two\n")

        with self.assertRaises(self.tool.PublicationError):
            self.publisher().publish()

        self.assertEqual(self.remote_head(), external_head)
        self.assertEqual(
            self.remote_bytes("logs/runs/run123/task-x/agent_output.txt"),
            b"external version\n",
        )

    def test_selected_environment_secret_blocks_without_disclosure_or_remote_change(self):
        secret_name = "PUBLISH_RUN_LOGS_TEST_SECRET"
        secret = "high-entropy-secret-value-7e3e01f86d"
        previous = os.environ.get(secret_name)
        os.environ[secret_name] = secret
        self.addCleanup(
            lambda: os.environ.pop(secret_name, None)
            if previous is None else os.environ.__setitem__(secret_name, previous)
        )
        self.write("agent_output.txt", f"prefix {secret} suffix\n")
        head = self.remote_head()
        publisher = self.tool.Publisher(
            self.repo, self.run_dir, "publish", "main",
            state_dir=self.state_dir, chunk_size=32, secret_names=(secret_name,),
        )
        stdout = io.StringIO()
        stderr = io.StringIO()

        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            with self.assertRaises(self.tool.PublicationError) as raised:
                publisher.publish()

        disclosure = stdout.getvalue() + stderr.getvalue() + str(raised.exception)
        self.assertNotIn(secret, disclosure)
        self.assertEqual(self.remote_head(), head)
        self.assertNotIn("logs/runs/run123/task-x/agent_output.txt", self.remote_paths())

    def test_symlinked_artifact_is_rejected_without_remote_change(self):
        outside = self.root / "outside-secret.txt"
        outside.write_text("must not publish\n")
        (self.task_dir / "agent_output.txt").symlink_to(outside)
        head = self.remote_head()

        with self.assertRaises(self.tool.PublicationError):
            self.publisher().publish()

        self.assertEqual(self.remote_head(), head)
        self.assertNotIn("logs/runs/run123/task-x/agent_output.txt", self.remote_paths())

    def test_redaction_markers_and_credential_shaped_text_are_not_blocked(self):
        self.write("agent_output.txt", "{\"out\": \"RSI_TOKEN=[REDACTED]\\nCLAUDE_CODE_MESSAGING_TOKEN=[REDACTED_CREDENTIAL]\\n"
                   "Authorization: Bearer opaque-credential-value-123456789 sk-notification api_key=example-placeholder-1\"}\n")
        self.assertEqual(self.publisher().publish()["status"], "uploaded")

    def test_inline_secret_in_local_credential_helper_is_refused_without_disclosure(self):
        self.write("agent_output.txt", "agent output\n")
        self.git(self.repo, "config", "--local", "credential.helper", "!f() { echo password=inline-helper-secret-42; }; f")
        before = self.remote_head()
        with self.assertRaises(self.tool.PublicationError) as raised:
            self.publisher().publish()
        self.assertIn("inline secret", str(raised.exception))
        self.assertNotIn("inline-helper-secret-42", str(raised.exception))
        self.assertEqual(self.remote_head(), before)

    def test_non_secret_local_credential_helper_is_passed_through(self):
        self.write("agent_output.txt", "agent output\n")
        self.git(self.repo, "config", "--local", "credential.helper", "cache --timeout=60")
        self.assertEqual(self.publisher().publish()["status"], "uploaded")

    def test_missing_git_identity_is_reported_before_any_upload(self):
        self.git(self.repo, "config", "--unset", "user.email")
        # Hide any global identity so the repository-level check is what decides.
        home = os.environ.get("HOME")
        os.environ["HOME"] = str(self.root / "no-global-config")
        self.addCleanup(lambda: os.environ.pop("HOME", None) if home is None else os.environ.__setitem__("HOME", home))
        before = self.remote_head()
        with self.assertRaises(self.tool.PublicationError) as raised:
            self.publisher()
        self.assertIn("user.email", str(raised.exception))
        self.assertEqual(self.remote_head(), before)

    def test_global_identity_is_used_when_repository_local_identity_is_absent(self):
        self.write("agent_output.txt", "global identity publication\n")
        config_root = self.root / "xdg-config"
        (config_root / "git").mkdir(parents=True)
        config_file = config_root / "git/config"
        for key, value in (("name", "Global Publication Test"), ("email", "global@example.invalid")):
            self.git(self.repo, "config", "--file", str(config_file), f"user.{key}", value)
            self.git(self.repo, "config", "--local", "--unset", f"user.{key}")
        with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(config_root)}):
            # Honor an existing host global override without editing it or HOME.
            expected = []
            for key in ("name", "email"):
                scope, value = self.git(self.repo, "config", "--show-scope", "--get",
                                       f"user.{key}").stdout.strip().split(None, 1)
                self.assertEqual(scope, "global")
                expected.append(value)
                self.assertNotEqual(self.git(self.repo, "config", "--local", "--get",
                                            f"user.{key}", check=False).returncode, 0)
            result = self.publisher().publish()
        self.assertEqual(result["status"], "uploaded")
        identity = self.git(self.remote, "show", "-s", "--format=%an%n%ae%n%cn%n%ce", "main").stdout.splitlines()
        self.assertEqual(identity, expected + expected)

    def test_explicit_secret_variable_is_checked_even_for_a_short_value(self):
        name = "PUBLICATION_TEST_EXPLICIT_VALUE"
        old = os.environ.get(name)
        os.environ[name] = "small7"
        self.addCleanup(lambda: os.environ.pop(name, None) if old is None else os.environ.__setitem__(name, old))
        self.write("agent_output.txt", "output small7 leaked\n")
        publisher = self.tool.Publisher(self.repo, self.run_dir, "publish", "main",
                                        state_dir=self.state_dir, secret_names=(name,))
        before = self.remote_head()
        with self.assertRaises(self.tool.PublicationError):
            publisher.publish()
        self.assertEqual(self.remote_head(), before)

    def test_unreadable_task_leaf_does_not_silently_remove_previously_published_evidence(self):
        if os.geteuid() == 0:
            self.skipTest("root can read chmod-000 directories")
        self.write("agent_output.txt", "keep this evidence\n")
        other = self.run_dir / "other-task"
        other.mkdir()
        (other / "agent_output.txt").write_text("other evidence\n")
        self.publisher().publish()
        before = self.remote_head()
        self.task_dir.chmod(0)
        try:
            with self.assertRaises(self.tool.PublicationError):
                self.publisher().publish()
        finally:
            self.task_dir.chmod(0o755)
        self.assertEqual(self.remote_head(), before)

    def test_final_publication_includes_result_marks_phase_and_is_idempotent(self):
        self.write("agent_output.txt", "done\n")
        publisher = self.publisher(chunk_size=1024)
        running = publisher.publish()
        self.assertEqual(running["status"], "uploaded")
        self.assertEqual(
            self.remote_json("logs/runs/run123/publication.json")["phase"], "running",
        )
        final_result = b'{"status": "failed", "success": false}\n'
        self.write("final_result.json", final_result)

        final = publisher.publish(final=True)

        self.assertEqual(final["status"], "uploaded")
        self.assertEqual(
            self.remote_bytes("logs/runs/run123/task-x/final_result.json"), final_result,
        )
        self.assertEqual(
            self.remote_json("logs/runs/run123/publication.json")["phase"], "final",
        )
        head = self.remote_head()
        again = publisher.publish(final=True)
        self.assertEqual(again["status"], "unchanged")
        self.assertEqual(again["commit"], head)
        self.assertEqual(self.remote_head(), head)

        later = publisher.publish()
        self.assertEqual(later["status"], "unchanged")
        self.assertTrue(later["final"])
        self.assertEqual(self.remote_head(), head)
        self.assertEqual(self.remote_json("logs/runs/run123/publication.json")["phase"], "final")

    def test_transfer_budget_allows_a_remote_slower_than_local_git_commands(self):
        self.write("agent_output.txt", "slow transport\n")
        real_run = subprocess.run

        def slow_transport(command, *args, **kwargs):
            # Simulate only network latency; local Git/index/object behavior stays real.
            if command[:2] in (["git", "fetch"], ["git", "push"]):
                if kwargs.get("timeout", 0) < 300:
                    raise subprocess.TimeoutExpired(command, kwargs.get("timeout"))
            return real_run(command, *args, **kwargs)

        with mock.patch.object(self.tool.subprocess, "run", side_effect=slow_transport):
            result = self.publisher().publish()
        self.assertEqual(result["status"], "uploaded")
        self.assertEqual(self.remote_bytes("logs/runs/run123/task-x/agent_output.txt"), b"slow transport\n")

    def test_final_compacts_periodic_objects_once_without_changing_history_or_checkout(self):
        publisher = self.publisher(chunk_size=None)
        payload = b"".join(hashlib.sha256(str(i).encode()).digest() for i in range(16384))
        original = self.tool._git
        repacks = []

        def record_repack(cwd, *args, **kwargs):
            if args[0] == "repack":
                repacks.append(Path(cwd))
            return original(cwd, *args, **kwargs)

        head = self.git(self.repo, "rev-parse", "HEAD").stdout
        index = (self.repo / ".git/index").read_bytes()
        commits = []
        with mock.patch.object(self.tool, "_git", side_effect=record_repack):
            for size in (128, 256, 384, 512):
                self.write("agent_output.txt", payload[:size * 1024])
                commits.append(publisher.publish()["commit"])
            self.assertEqual(repacks, [], "periodic snapshots must not trigger compaction")
            objects = publisher.git_dir / "objects"
            before = sum(path.stat().st_size for path in objects.rglob("*") if path.is_file())
            self.write("final_result.json", '{"status":"completed"}')
            final = publisher.publish(final=True)
            after = sum(path.stat().st_size for path in objects.rglob("*") if path.is_file())
            self.assertLess(after, before // 2, "similar snapshot blobs should be delta-packed")
            self.assertEqual(repacks, [publisher.git_dir])
            self.assertEqual(publisher.publish(final=True)["status"], "unchanged")
            self.assertEqual(publisher.publish()["status"], "unchanged")
            self.assertEqual(repacks, [publisher.git_dir], "successful final retries must not repack again")
            self.write("final_result.json", '{"status":"completed","recovered":true}')
            amended_result = publisher.publish(final=True)
            self.assertEqual(amended_result["status"], "uploaded")
            self.assertEqual(repacks, [publisher.git_dir, publisher.git_dir])
        self.assertEqual(self.remote_bytes("logs/runs/run123/task-x/agent_output.txt"), payload)
        for commit in (*commits, final["commit"]):
            self.git(self.remote, "merge-base", "--is-ancestor", commit, self.remote_head())
        self.assertEqual(self.git(self.repo, "rev-parse", "HEAD").stdout, head)
        self.assertEqual((self.repo / ".git/index").read_bytes(), index)
        self.assertEqual((self.task_dir / "agent_output.txt").read_bytes(), payload)
        self.git(publisher.git_dir, "fsck", "--full")

    def test_repack_timeout_stops_its_child_before_releasing_cache_access(self):
        # A git repack timeout must stop pack-objects as well as its Git parent.
        executable = self.root / "bin/git"
        executable.parent.mkdir()
        executable.write_text(
            f"#!{sys.executable}\n"
            "import pathlib, subprocess, sys, time\n"
            "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], "
            "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
            "pathlib.Path(sys.argv[2]).write_text(str(child.pid))\n"
            "time.sleep(60)\n"
        )
        executable.chmod(0o755)
        child_file = self.root / "repack-child.pid"

        def child_running(pid):
            try:
                return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] not in ("Z", "X")
            except (FileNotFoundError, ProcessLookupError):
                return False

        try:
            with mock.patch.dict(os.environ, {"PATH": f"{executable.parent}:{os.environ['PATH']}"}):
                with self.assertRaisesRegex(self.tool.PublicationError, "timed out"):
                    self.tool._git(self.root, "repack", str(child_file), timeout=0.5)
            self.assertTrue(child_file.is_file(), "fixture must start a real child before timeout")
            pid = int(child_file.read_text())
            deadline = time.monotonic() + 3
            while child_running(pid) and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertFalse(child_running(pid), "timed-out repack left a cache writer alive")
        finally:
            if child_file.is_file():
                pid = int(child_file.read_text())
                if child_running(pid):
                    try:
                        os.kill(pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass

    def test_restart_after_a_lost_final_push_response_keeps_final_status(self):
        self.write("agent_output.txt", "finished\n")
        self.write("final_result.json", '{"status":"completed"}')
        original = self.tool._git

        def lost_response(cwd, *args, **kwargs):
            result = original(cwd, *args, **kwargs)
            if args[0] == "push":
                raise self.tool.PublicationError("simulated lost push response")
            return result

        with mock.patch.object(self.tool, "_git", side_effect=lost_response):
            with self.assertRaises(self.tool.PublicationError):
                self.publisher().publish(final=True)
        before = self.remote_head()
        self.assertEqual(self.remote_json("logs/runs/run123/publication.json")["phase"], "final")

        result = self.publisher().publish()

        self.assertEqual(result["status"], "unchanged")
        self.assertTrue(result["final"])
        self.assertEqual(self.remote_head(), before)
        self.assertEqual(self.remote_json("logs/runs/run123/publication.json")["phase"], "final")
        state = json.loads((self.state_dir / "state.json").read_text())
        self.assertEqual(state.get("compacted_commit"), result["commit"],
                         "a lost final push response must still compact on its unchanged retry")

    def test_different_runs_share_objects_but_keep_independent_state_and_indexes(self):
        self.write("agent_output.txt", "first run\n")
        second_run = self.repo / "logs/runs/run456"
        second_task = second_run / "task-x"
        second_task.mkdir(parents=True)
        (second_task / "agent_output.txt").write_text("second run\n")
        second_state = self.root / "second-state"
        second = self.tool.Publisher(self.repo, second_run, "publish", "main",
                                     state_dir=second_state, chunk_size=32)
        fetch_stores = set()
        original = self.tool._git

        def record_store(cwd, *args, **kwargs):
            if args[0] == "fetch":
                fetch_stores.add(Path(cwd))
            return original(cwd, *args, **kwargs)

        before_head = self.git(self.repo, "rev-parse", "HEAD").stdout
        before_index = (self.repo / ".git/index").read_bytes()
        before_status = self.git(self.repo, "status", "--porcelain=v1").stdout
        with mock.patch.object(self.tool, "_git", side_effect=record_store):
            first = self.publisher().publish()
            second_result = second.publish()
            again = self.publisher().publish()
        self.assertEqual(len(fetch_stores), 1, "each run must reuse the same private object cache")
        cache = fetch_stores.pop()
        self.assertFalse((self.state_dir / "objects.git").exists())
        self.assertFalse((second_state / "objects.git").exists())
        self.assertFalse((cache / "index").exists(), "indexes must remain per-run")
        self.assertEqual(again["status"], "unchanged")
        self.assertEqual(again["commit"], first["commit"])
        self.assertEqual(json.loads((second_state / "state.json").read_text())["last_commit"],
                         second_result["commit"])
        self.assertEqual(self.remote_bytes("logs/runs/run123/task-x/agent_output.txt"), b"first run\n")
        self.assertEqual(self.remote_bytes("logs/runs/run456/task-x/agent_output.txt"), b"second run\n")
        self.assertEqual(self.git(self.repo, "rev-parse", "HEAD").stdout, before_head)
        self.assertEqual((self.repo / ".git/index").read_bytes(), before_index)
        self.assertEqual(self.git(self.repo, "status", "--porcelain=v1").stdout, before_status)

    def test_different_run_waits_for_short_shared_cache_initialization(self):
        first = self.publisher()
        second_run = self.repo / "logs/runs/run456"
        second_task = second_run / "task-x"
        second_task.mkdir(parents=True)
        (second_task / "agent_output.txt").write_text("second run\n")
        second = self.tool.Publisher(self.repo, second_run, "publish", "main",
                                     state_dir=self.root / "second-state")
        started = threading.Event()

        def publish():
            started.set()
            return second.publish()

        with ThreadPoolExecutor(max_workers=1) as executor:
            with first._locked("init.lock", first.git_dir.parent):
                future = executor.submit(publish)
                self.assertTrue(started.wait(timeout=5))
                with self.assertRaises(FutureTimeout):
                    future.result(timeout=0.2)
            result = future.result(timeout=10)
        self.assertEqual(result["status"], "uploaded")
        self.assertEqual(self.remote_bytes("logs/runs/run456/task-x/agent_output.txt"), b"second run\n")

    def test_failed_push_commit_remains_reachable_during_shared_cache_gc(self):
        self.write("agent_output.txt", "keep retry data\n")
        hook = self.remote / "hooks/pre-receive"
        hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)
        stores = set()
        original = self.tool._git

        def record_store(cwd, *args, **kwargs):
            if args[0] == "fetch":
                stores.add(Path(cwd))
            return original(cwd, *args, **kwargs)

        with mock.patch.object(self.tool, "_git", side_effect=record_store):
            with self.assertRaises(self.tool.PublicationError):
                self.publisher().publish(final=True)
        state = json.loads((self.state_dir / "state.json").read_text())
        cache = stores.pop()
        self.git(cache, "gc", "--prune=now")
        self.assertEqual(self.git(cache, "cat-file", "-e", state["pending_commit"], check=False).returncode,
                         0, "pending retry commit must be pinned by a Git ref, not only JSON")
        hook.unlink()
        result = self.publisher().publish()
        self.assertTrue(result["final"])
        self.assertEqual(self.remote_json("logs/runs/run123/publication.json")["phase"], "final")

    def test_legacy_unreferenced_pending_commit_is_imported_without_removing_old_cache(self):
        self.write("agent_output.txt", "old pending snapshot\n")
        hook = self.remote / "hooks/pre-receive"
        hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)
        publisher = self.publisher()
        with self.assertRaises(self.tool.PublicationError):
            publisher.publish(final=True)
        pending = json.loads((self.state_dir / "state.json").read_text())["pending_commit"]
        legacy = self.state_dir / "objects.git"
        publisher.git_dir.rename(legacy)
        # The previous implementation stored pending OIDs only in JSON.
        for ref in self.git(legacy, "for-each-ref", "--format=%(refname)").stdout.splitlines():
            self.git(legacy, "update-ref", "-d", ref)
        self.assertEqual(self.git(legacy, "cat-file", "-e", pending).returncode, 0)
        hook.unlink()
        self.write("agent_output.txt", "new snapshot after restart\n")
        resumed = self.publisher()
        snapshot = resumed._snapshot

        def check_migration(root, final):
            self.assertEqual(self.git(resumed.git_dir, "cat-file", "-e", pending, check=False).returncode,
                             0, "import legacy retry objects before building another snapshot")
            pinned = self.git(resumed.git_dir, "for-each-ref", "--format=%(objectname)").stdout
            self.assertIn(pending, pinned)
            return snapshot(root, final)

        with mock.patch.object(resumed, "_snapshot", side_effect=check_migration):
            result = resumed.publish()
        self.assertTrue(result["final"])
        self.assertTrue(legacy.is_dir(), "legacy cache cleanup requires separate approval")
        self.assertEqual(self.remote_bytes("logs/runs/run123/task-x/agent_output.txt"),
                         b"new snapshot after restart\n")

    def test_interleaved_fetches_for_different_branches_do_not_share_fetch_head(self):
        self.write("agent_output.txt", "main run\n")
        self.git(self.repo, "checkout", "-b", "other")
        (self.repo / "other-branch.txt").write_text("other branch only\n")
        self.git(self.repo, "add", "other-branch.txt")
        self.git(self.repo, "commit", "-m", "other branch")
        self.git(self.repo, "push", "publish", "other")
        self.git(self.repo, "checkout", "main")
        second_run = self.repo / "logs/runs/run456"
        second_task = second_run / "task-x"
        second_task.mkdir(parents=True)
        (second_task / "agent_output.txt").write_text("other branch run\n")
        second = self.tool.Publisher(self.repo, second_run, "publish", "other",
                                     state_dir=self.root / "second-state")
        original, interleaved = self.tool._git, []

        def interleave(cwd, *args, **kwargs):
            result = original(cwd, *args, **kwargs)
            if args[0] == "fetch" and not interleaved:
                interleaved.append(True)
                second.publish()
            return result

        with mock.patch.object(self.tool, "_git", side_effect=interleave):
            result = self.publisher().publish()
        self.assertEqual(result["status"], "uploaded")
        self.assertNotIn("other-branch.txt", self.remote_paths())
        self.assertNotIn("logs/runs/run456/task-x/agent_output.txt", self.remote_paths())
        self.assertEqual(self.remote_bytes("logs/runs/run123/task-x/agent_output.txt"), b"main run\n")
        self.assertEqual(self.git(self.remote, "show", "other:logs/runs/run456/task-x/agent_output.txt").stdout,
                         "other branch run\n")


if __name__ == "__main__":
    unittest.main()
