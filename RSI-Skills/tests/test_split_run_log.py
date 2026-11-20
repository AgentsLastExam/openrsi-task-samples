from __future__ import annotations

import copy
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / ".agents/skills/rsi-task-runner/scripts/split_run_log.py"


class SplitRunLogTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue(SCRIPT.is_file(), "lossless log splitter is not implemented")
        spec = importlib.util.spec_from_file_location("split_run_log", SCRIPT)
        self.tool = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.tool)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def source(self, data=b"abcdefghijk", name="trajectory.json"):
        path = self.root / name
        path.write_bytes(data)
        return path

    def manifest(self, directory):
        return json.loads((directory / "manifest.json").read_text())

    def write_manifest(self, directory, manifest):
        (directory / "manifest.json").write_text(json.dumps(manifest))

    def assert_restore_rejected(self, directory):
        before = set(self.root.iterdir())
        output = self.root / "restored.log"
        with self.assertRaises((ValueError, OSError)):
            self.tool.restore_log(directory, output)
        self.assertFalse(output.exists())
        self.assertEqual(set(self.root.iterdir()), before, "temporary file leaked")

    def test_binary_and_utf8_roundtrip_preserves_source(self):
        data = bytes(range(256)) + "日志\n🙂\r\n".encode() + b"\x00\xff"
        source = self.source(data)
        before = source.stat()
        directory = self.tool.split_log(source, chunk_size=7)
        self.assertEqual(directory, self.root / "trajectory.json.parts")
        manifest = self.manifest(directory)
        self.assertEqual(manifest["version"], 1)
        self.assertEqual(manifest["source_name"], "trajectory.json")
        self.assertEqual(manifest["source_size"], len(data))
        self.assertEqual(manifest["source_sha256"], hashlib.sha256(data).hexdigest())
        self.assertEqual(manifest["chunk_size"], 7)
        chunks = []
        for index, part in enumerate(manifest["parts"], start=1):
            self.assertEqual(part["file"], f"part-{index:06d}.bin")
            chunk = (directory / part["file"]).read_bytes()
            self.assertEqual(part["size"], len(chunk))
            self.assertLessEqual(len(chunk), 7)
            self.assertEqual(part["sha256"], hashlib.sha256(chunk).hexdigest())
            chunks.append(chunk)
        self.assertEqual(b"".join(chunks), data)
        output = self.root / "restored.log"
        self.assertEqual(self.tool.restore_log(directory, output), output)
        self.assertEqual(output.read_bytes(), data)
        self.assertEqual(source.read_bytes(), data)
        self.assertEqual(source.stat().st_mtime_ns, before.st_mtime_ns)
        self.assertEqual(source.stat().st_ino, before.st_ino)

    def test_empty_exact_boundary_and_one_byte_over(self):
        for length, sizes in [(0, []), (4, [4]), (8, [4, 4]), (9, [4, 4, 1])]:
            with self.subTest(length=length):
                source = self.source(b"x" * length, f"{length}.log")
                directory = self.tool.split_log(source, chunk_size=4)
                self.assertEqual([p["size"] for p in self.manifest(directory)["parts"]], sizes)
                output = self.root / f"{length}.restored"
                self.tool.restore_log(directory, output)
                self.assertEqual(output.read_bytes(), source.read_bytes())

    def test_default_chunks_are_capped_at_eighty_mib(self):
        source = self.source(b"")
        with source.open("wb") as stream:
            stream.truncate(80 * 1024 * 1024 + 1)
        directory = self.tool.split_log(source)
        self.assertEqual([p["size"] for p in self.manifest(directory)["parts"]],
                         [80 * 1024 * 1024, 1])

    def test_invalid_chunk_sizes_create_nothing(self):
        source = self.source()
        for size in (0, -1, True, 1.5, 80 * 1024 * 1024 + 1):
            with self.subTest(size=size), self.assertRaises(ValueError):
                self.tool.split_log(source, chunk_size=size)
        self.assertEqual(set(self.root.iterdir()), {source})

    def test_existing_parts_directory_is_never_changed(self):
        source = self.source()
        directory = self.root / "trajectory.json.parts"
        directory.mkdir()
        sentinel = directory / "keep"
        sentinel.write_bytes(b"preserve")
        with self.assertRaises((ValueError, OSError)):
            self.tool.split_log(source, chunk_size=4)
        self.assertEqual(list(directory.iterdir()), [sentinel])
        self.assertEqual(sentinel.read_bytes(), b"preserve")

    def test_corrupt_missing_truncated_or_extended_chunk_leaves_no_output(self):
        for change in ("corrupt", "missing", "truncate", "extend"):
            with self.subTest(change=change):
                directory = self.tool.split_log(self.source(name=change), chunk_size=4)
                part = directory / self.manifest(directory)["parts"][0]["file"]
                if change == "missing":
                    part.unlink()
                else:
                    part.write_bytes({"corrupt": b"Xbcd", "truncate": b"abc",
                                      "extend": b"abcde"}[change])
                self.assert_restore_rejected(directory)

    def test_total_hash_mismatch_leaves_no_output(self):
        directory = self.tool.split_log(self.source(), chunk_size=4)
        manifest = self.manifest(directory)
        manifest["source_sha256"] = "0" * 64
        self.write_manifest(directory, manifest)
        self.assert_restore_rejected(directory)

    def test_invalid_manifest_shapes_sizes_hashes_and_order_are_rejected(self):
        directory = self.tool.split_log(self.source(), chunk_size=4)
        valid = self.manifest(directory)
        invalid = [None, [], {}, {**valid, "version": 2}, {**valid, "version": True},
                   {**valid, "source_size": -1}, {**valid, "source_size": True},
                   {**valid, "source_size": 12}, {**valid, "chunk_size": 0},
                   {**valid, "source_sha256": "not-a-hash"},
                   {**valid, "parts": list(reversed(valid["parts"]))},
                   {**valid, "parts": valid["parts"] + [valid["parts"][0]]}]
        for field, value in [("size", -1), ("size", 5), ("size", True),
                             ("sha256", "z" * 64), ("file", None)]:
            changed = copy.deepcopy(valid)
            changed["parts"][0][field] = value
            invalid.append(changed)
        for manifest in invalid:
            with self.subTest(manifest=manifest):
                self.write_manifest(directory, manifest)
                self.assert_restore_rejected(directory)

    def test_traversal_absolute_and_non_basename_paths_are_rejected(self):
        directory = self.tool.split_log(self.source(), chunk_size=4)
        valid = self.manifest(directory)
        for field in ("source_name", "file"):
            for name in ("../outside", "/tmp/outside", "sub/part.bin", "sub\\part.bin", ".", ".."):
                manifest = copy.deepcopy(valid)
                target = manifest if field == "source_name" else manifest["parts"][0]
                target[field] = name
                with self.subTest(field=field, name=name):
                    self.write_manifest(directory, manifest)
                    self.assert_restore_rejected(directory)

    def test_invalid_json_and_duplicate_keys_are_rejected(self):
        directory = self.tool.split_log(self.source(), chunk_size=4)
        valid = json.dumps(self.manifest(directory))
        for text in ("{", valid[:-1] + ', "version": 1}'):
            (directory / "manifest.json").write_text(text)
            self.assert_restore_rejected(directory)

    def test_source_symlink_and_linked_parent_are_rejected(self):
        source = self.source()
        link = self.root / "linked.log"
        link.symlink_to(source)
        with self.assertRaises((ValueError, OSError)):
            self.tool.split_log(link)
        parent = self.root / "linked-parent"
        parent.symlink_to(self.root, target_is_directory=True)
        with self.assertRaises((ValueError, OSError)):
            self.tool.split_log(parent / source.name)
        self.assertFalse((self.root / "linked.log.parts").exists())
        self.assertFalse((self.root / "trajectory.json.parts").exists())

    def test_restore_rejects_linked_parts_directory_manifest_and_part(self):
        directory = self.tool.split_log(self.source(), chunk_size=4)
        link = self.root / "linked-parts"
        link.symlink_to(directory, target_is_directory=True)
        self.assert_restore_rejected(link)
        for filename in ("part-000001.bin", "manifest.json"):
            path = directory / filename
            saved = self.root / f"saved-{filename}"
            path.rename(saved)
            path.symlink_to(saved)
            self.assert_restore_rejected(directory)
            path.unlink()
            saved.rename(path)

    def test_restore_never_overwrites_existing_file_or_dangling_symlink(self):
        directory = self.tool.split_log(self.source(), chunk_size=4)
        output = self.root / "existing"
        output.write_bytes(b"keep")
        with self.assertRaises((ValueError, OSError)):
            self.tool.restore_log(directory, output)
        self.assertEqual(output.read_bytes(), b"keep")
        output.unlink()
        output.symlink_to(self.root / "missing-target")
        with self.assertRaises((ValueError, OSError)):
            self.tool.restore_log(directory, output)
        self.assertTrue(output.is_symlink())
        self.assertFalse((self.root / "missing-target").exists())

    def test_restore_rejects_symlinked_output_parent(self):
        directory = self.tool.split_log(self.source(), chunk_size=4)
        link = self.root / "linked-parent"
        link.symlink_to(self.root, target_is_directory=True)
        with self.assertRaises((ValueError, OSError)):
            self.tool.restore_log(directory, link / "restored.log")
        self.assertFalse((self.root / "restored.log").exists())

    def test_chunks_survive_git_line_ending_conversion_and_inherited_filters(self):
        data = b"line one\nline two\n" * 20
        source = self.source(data)
        directory = self.tool.split_log(source, chunk_size=36)
        (self.root / ".gitattributes").write_text("*.bin filter=poison\n")
        for args in (["init", "--quiet"], ["config", "core.autocrlf", "true"],
                     ["config", "filter.poison.clean", "sed s/line/POISON/g"],
                     ["config", "filter.poison.smudge", "sed s/line/POISON/g"],
                     ["add", "--", directory.name]):
            subprocess.run(["git", *args], cwd=self.root, check=True, capture_output=True)
        for part in self.manifest(directory)["parts"]:
            staged = subprocess.run(["git", "show", f":{directory.name}/{part['file']}"],
                                    cwd=self.root, check=True, capture_output=True)
            self.assertEqual(staged.stdout, (directory / part["file"]).read_bytes())
        checkout = self.root / "checkout"
        checkout.mkdir()
        subprocess.run(["git", "checkout-index", "--all", f"--prefix={checkout}/"],
                       cwd=self.root, check=True, capture_output=True)
        copied = checkout / directory.name
        for part in self.manifest(directory)["parts"]:
            self.assertEqual((copied / part["file"]).read_bytes(),
                             (directory / part["file"]).read_bytes())
        output = self.root / "git-restored.log"
        self.tool.restore_log(copied, output)
        self.assertEqual(output.read_bytes(), data)

    def test_hard_linked_source_manifest_and_chunks_are_rejected(self):
        source = self.source()
        linked = self.root / "linked.log"
        os.link(source, linked)
        with self.assertRaises((ValueError, OSError)):
            self.tool.split_log(source)
        linked.unlink()
        directory = self.tool.split_log(source, chunk_size=4)
        for filename in ("manifest.json", "part-000001.bin"):
            os.link(directory / filename, linked)
            self.assert_restore_rejected(directory)
            linked.unlink()

    def test_nonregular_source_is_rejected_without_creating_parts(self):
        source = self.root / "not-regular"
        source.mkdir()
        with self.assertRaises((ValueError, OSError)):
            self.tool.split_log(source)
        source.rmdir()
        os.mkfifo(source)
        with self.assertRaises((ValueError, OSError)):
            self.tool.split_log(source)
        self.assertEqual(set(self.root.iterdir()), {source})

    def test_cli_roundtrip_and_invalid_chunk_limits(self):
        source = self.source(b"hello\x00world\n")
        result = subprocess.run([sys.executable, str(SCRIPT), "split", str(source)],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        directory = self.root / "trajectory.json.parts"
        self.assertEqual(self.manifest(directory)["chunk_size"], 80 * 1024 * 1024)
        self.assertIn(str(directory), result.stdout)
        self.assertIn("original", result.stdout.lower())
        self.assertIn("not", result.stdout.lower())
        self.assertIn("stage", result.stdout.lower())
        output = self.root / "restored.log"
        result = subprocess.run([sys.executable, str(SCRIPT), "restore", str(directory),
                                 "--output", str(output)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(output.read_bytes(), source.read_bytes())
        for size in ("0", "-1", "81", "nan", "0.5"):
            result = subprocess.run([sys.executable, str(SCRIPT), "split", str(source),
                                     "--chunk-mib", size], capture_output=True, text=True)
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertNotIn("Traceback", result.stderr)

    def test_cli_accepts_eighty_mib_and_restores_legacy_fifty_mib(self):
        for size in (50, 80):
            with self.subTest(size=size):
                source = self.source(b"complete log\n", f"{size}.log")
                result = subprocess.run(
                    [sys.executable, str(SCRIPT), "split", str(source),
                     "--chunk-mib", str(size)], capture_output=True, text=True,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                directory = source.with_name(source.name + ".parts")
                self.assertEqual(self.manifest(directory)["chunk_size"], size * 1024 * 1024)
                output = self.root / f"{size}.restored"
                self.tool.restore_log(directory, output)
                self.assertEqual(output.read_bytes(), source.read_bytes())


if __name__ == "__main__":
    unittest.main()
