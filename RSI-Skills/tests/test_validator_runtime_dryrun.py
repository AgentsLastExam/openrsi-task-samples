from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock


SCRIPT = (
    Path(__file__).resolve().parents[1]
    / ".agents/skills/harbor-task-validator/scripts/runtime_dryrun.py"
)
SPEC = importlib.util.spec_from_file_location("validator_runtime_dryrun", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
DRYRUN = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(DRYRUN)
REAL_RUN = subprocess.run


class RuntimeDryrunTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.site = self.root / "site"
        self.site.mkdir()
        self.source = self.root / "probe.py"
        self.report = self.root / "report.json"
        self.write_package("fixturepkg/__init__.py", "exported = object()\n")

    def write_package(self, relative: str, content: str = "") -> Path:
        path = self.site / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        if relative.endswith(".so"):
            with Path(sys.executable).open("rb") as stream:
                header = bytearray(stream.read(20))
            header[16:18] = (3).to_bytes(2, "little" if header[5] == 1 else "big")
            path.write_bytes(header + content.encode())  # ldd itself is mocked
        else:
            path.write_text(content)
        return path

    def run_probe(
        self,
        source: str,
        *,
        ignored: tuple[str, ...] = (),
        ldd_stdout: str = "",
        ldd_stderr: str = "",
        ldd_returncode: int = 0,
        ldd_error: Exception | None = None,
        extra: tuple[str, ...] = (),
    ) -> tuple[int, dict, str]:
        self.source.write_text(source)

        def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess:
            if command[0] == "ldd":
                if ldd_error is not None:
                    raise ldd_error
                return subprocess.CompletedProcess(
                    command, ldd_returncode, ldd_stdout, ldd_stderr,
                )
            # Keep imports real and isolated, adding only our temporary package
            # fixtures to the child interpreter's search path.
            self.assertEqual(command[:3], [sys.executable, "-I", "-c"])
            code = command[3]
            if not code.startswith("from __future__ import "):
                code = f"import sys; sys.path.insert(0, {str(self.site)!r});\n{code}"
            return REAL_RUN([*command[:3], code], **kwargs)

        argv = [
            str(SCRIPT), "--sources", str(self.source),
            "--ldd-roots", str(self.site), "--report", str(self.report),
        ]
        if ignored:
            argv.extend(["--ignore-modules", *ignored])
        argv.extend(extra)
        output = io.StringIO()
        with (
            mock.patch.object(sys, "argv", argv),
            mock.patch.object(DRYRUN.subprocess, "run", side_effect=run),
            contextlib.redirect_stdout(output),
        ):
            status = DRYRUN.main()
        return status, json.loads(self.report.read_text()), output.getvalue()

    def test_non_elf_shared_object_names_are_skipped(self) -> None:
        # Debug symbol files such as lib.so.sym are not ELF; ldd would exit 1 on them.
        self.write_package("fixturepkg/__init__.py")
        sym = self.site / "fixturepkg" / "libnative.so.sym"
        sym.write_text("MODULE Linux x86_64 debug symbols")
        status, report, _ = self.run_probe(
            "import fixturepkg\n",
            ldd_error=AssertionError("non-ELF files must not reach ldd"),
        )
        self.assertEqual(status, 0)
        self.assertEqual(report["ldd_errors"], [])

    def test_unreadable_elf_candidate_blocks_with_its_path_and_cause(self) -> None:
        native = self.write_package("fixturepkg/native.so")
        original_open = Path.open
        for error in (PermissionError("permission denied"), OSError("I/O error")):
            with self.subTest(error=type(error).__name__):
                def open_path(path, *args, **kwargs):
                    if path == native:
                        raise error
                    return original_open(path, *args, **kwargs)

                with mock.patch.object(Path, "open", new=open_path):
                    status, report, output = self.run_probe("import fixturepkg\n")

                self.assertEqual(status, 1)
                self.assertIn(str(native), json.dumps(report["ldd_errors"]))
                self.assertIn(str(error), json.dumps(report["ldd_errors"]))
                self.assertIn(str(native), output)

    def test_import_checks_the_requested_submodule(self) -> None:
        status, report, _ = self.run_probe("import fixturepkg.missing as alias\n")

        self.assertEqual(status, 0)  # diagnostic finding, not a task verdict
        self.assertEqual(report["scan_status"], "complete")
        self.assertIn("fixturepkg.missing", json.dumps(report["import_failures"]))
        self.assertIn(str(self.source), json.dumps(report["import_failures"]))

    def test_from_import_checks_the_requested_symbol(self) -> None:
        status, report, _ = self.run_probe("from fixturepkg import missing as alias\n")

        self.assertEqual(status, 0)
        self.assertIn("missing", json.dumps(report["import_failures"]))

    def test_from_import_checks_symbols_in_builtin_modules(self) -> None:
        status, report, _ = self.run_probe("from sys import nonexistent_dryrun_symbol\n")

        self.assertEqual(status, 0)
        self.assertIn("nonexistent_dryrun_symbol", json.dumps(report["import_failures"]))

    def test_from_import_accepts_exported_nonmodule_symbols(self) -> None:
        status, report, _ = self.run_probe("from fixturepkg import exported as alias\n")

        self.assertEqual(status, 0)
        self.assertEqual(report["import_failures"], {})

    def test_from_import_executes_the_requested_submodule(self) -> None:
        self.write_package("fixturepkg/broken.py", "raise RuntimeError('broken child')\n")

        status, report, _ = self.run_probe("from fixturepkg import broken\n")

        self.assertEqual(status, 0)
        self.assertIn("broken child", json.dumps(report["import_failures"]))

    def test_from_import_checks_each_name_in_a_multi_name_import(self) -> None:
        status, report, _ = self.run_probe("from fixturepkg import exported, missing\n")

        self.assertEqual(status, 0)
        self.assertIn("missing", json.dumps(report["import_failures"]))

    def test_successful_imports_do_not_walk_unrelated_package_contents(self) -> None:
        self.write_package("fixturepkg/child.py", "value = 1\n")
        self.write_package("fixturepkg/unrelated.py", "raise RuntimeError('not requested')\n")

        status, report, _ = self.run_probe(
            "import fixturepkg.child as child\nfrom fixturepkg import child, exported\n"
        )

        self.assertEqual(status, 0)
        self.assertEqual(report["import_failures"], {})

    def test_framework_exclusions_skip_the_package_and_its_descendants(self) -> None:
        status, report, _ = self.run_probe(
            "import absentframework\nimport absentframework.extension\n"
            "from absentframework.extension import unavailable\n",
            ignored=("absentframework",),
        )

        self.assertEqual(status, 0)
        self.assertEqual(report["import_failures"], {})

    def test_dotted_framework_exclusion_skips_descendants(self) -> None:
        status, report, _ = self.run_probe(
            "import fixturepkg.framework.child\nfrom fixturepkg.framework import value\n",
            ignored=("fixturepkg.framework",),
        )

        self.assertEqual(status, 0)
        self.assertEqual(report["import_failures"], {})

    def test_dotted_framework_exclusion_does_not_skip_sibling_modules(self) -> None:
        status, report, _ = self.run_probe(
            "import fixturepkg.framework.child\nimport fixturepkg.other.missing\n",
            ignored=("fixturepkg.framework",),
        )

        self.assertEqual(status, 0)
        self.assertIn("fixturepkg.other.missing", json.dumps(report["import_failures"]))
        self.assertNotIn("framework", json.dumps(report["import_failures"]))

    def test_dotted_framework_exclusion_skips_from_import_of_that_submodule(self) -> None:
        status, report, _ = self.run_probe(
            "from fixturepkg import framework\n", ignored=("fixturepkg.framework",),
        )

        self.assertEqual(status, 0)
        self.assertEqual(report["import_failures"], {})

    def test_framework_exclusion_does_not_match_unrelated_prefixes(self) -> None:
        status, report, _ = self.run_probe(
            "import absentframework_extra.child\n", ignored=("absentframework",),
        )

        self.assertEqual(status, 0)
        self.assertIn("absentframework_extra.child", json.dumps(report["import_failures"]))

    def test_source_local_imports_remain_skipped(self) -> None:
        status, report, _ = self.run_probe("import probe.child\nfrom probe import value\n")

        self.assertEqual(status, 0)
        self.assertEqual(report["import_failures"], {})

    def test_relative_imports_remain_skipped(self) -> None:
        status, report, _ = self.run_probe("from .sibling import value\n")

        self.assertEqual(status, 0)
        self.assertEqual(report["import_failures"], {})
        self.assertIn("from .sibling import value", report["imports_deferred"])

    def test_syntax_errors_remain_blocking(self) -> None:
        status, report, _ = self.run_probe("import (\n")

        self.assertEqual(status, 1)
        self.assertIn("syntax error", json.dumps(report["import_failures"]))

    def test_missing_ldd_executable_blocks_with_a_diagnostic(self) -> None:
        self.write_package("fixturepkg/native.so")

        status, report, output = self.run_probe(
            "import fixturepkg\n", ldd_error=FileNotFoundError("ldd unavailable"),
        )

        self.assertEqual(status, 1)
        self.assertTrue(report["ldd_errors"])
        self.assertIn("ldd", output)
        self.assertEqual(report["missing_libraries_of_unimported_packages"], {})

    def test_ldd_timeout_blocks_with_a_diagnostic(self) -> None:
        self.write_package("fixturepkg/native.so")

        status, report, output = self.run_probe(
            "import fixturepkg\n", ldd_error=subprocess.TimeoutExpired(["ldd"], 600),
        )

        self.assertEqual(status, 1)
        self.assertIn("600", json.dumps(report["ldd_errors"]))
        self.assertIn("ldd", output)

    def test_failed_ldd_execution_blocks_with_its_exit_status_and_stderr(self) -> None:
        self.write_package("fixturepkg/native.so")

        status, report, _ = self.run_probe(
            "import fixturepkg\n", ldd_returncode=2, ldd_stderr="loader inspection failed",
        )

        self.assertEqual(status, 1)
        self.assertIn("2", json.dumps(report["ldd_errors"]))
        self.assertIn("loader inspection failed", json.dumps(report["ldd_errors"]))

    def test_ldd_permission_error_becomes_a_reported_failure(self) -> None:
        self.write_package("fixturepkg/native.so")

        try:
            status, report, _ = self.run_probe(
                "import fixturepkg\n", ldd_error=PermissionError("ldd permission denied"),
            )
        except PermissionError:
            self.fail("ldd execution errors must produce a failed validation report")

        self.assertEqual(status, 1)
        self.assertIn("permission denied", json.dumps(report["ldd_errors"]))

    def test_single_object_ldd_output_is_attributed_to_the_imported_package(self) -> None:
        native = self.write_package("fixturepkg/native.so")

        status, report, _ = self.run_probe(
            "import fixturepkg\n", ldd_stdout="\tlibrequired.so => not found\n",
        )

        self.assertEqual(status, 0)
        self.assertEqual(report["missing_shared_libraries"], {"librequired.so": [str(native)]})

    def test_dotted_import_keeps_package_based_shared_library_classification(self) -> None:
        self.write_package("fixturepkg/child.py")
        native = self.write_package("fixturepkg/native.so")

        status, report, _ = self.run_probe(
            "import fixturepkg.child\n",
            ldd_stdout=f"{native}:\n\tlibrequired.so => not found\n",
        )

        self.assertEqual(status, 0)
        self.assertEqual(report["import_failures"], {})
        self.assertEqual(report["missing_shared_libraries"], {"librequired.so": [str(native)]})

    def test_from_import_keeps_package_based_shared_library_classification(self) -> None:
        native = self.write_package("fixturepkg/native.so")

        status, report, _ = self.run_probe(
            "from fixturepkg import exported\n",
            ldd_stdout=f"{native}:\n\tlibrequired.so => not found\n",
        )

        self.assertEqual(status, 0)
        self.assertEqual(report["import_failures"], {})
        self.assertEqual(report["missing_shared_libraries"], {"librequired.so": [str(native)]})

    def test_launch_excluded_packages_still_have_required_libraries_checked(self) -> None:
        native = self.write_package("fixturepkg/native.so")

        status, report, _ = self.run_probe(
            "import fixturepkg.framework\n", ignored=("fixturepkg",),
            ldd_stdout=f"{native}:\n\tlibrequired.so => not found\n",
        )

        self.assertEqual(status, 0)
        self.assertEqual(report["import_failures"], {})
        self.assertEqual(report["missing_shared_libraries"], {"librequired.so": [str(native)]})

    def test_optional_and_unimported_libraries_keep_their_nonblocking_policy(self) -> None:
        native = self.write_package("fixturepkg/native.so")
        unrelated = self.write_package("unrelated/native.so")

        status, report, _ = self.run_probe(
            "import fixturepkg\n",
            ldd_stdout=(
                f"{native}:\n\tlibcuda.so.1 => not found\n"
                f"{unrelated}:\n\tlibrequired.so => not found\n"
            ),
        )

        self.assertEqual(status, 0)
        self.assertEqual(report["missing_optional_libraries"], {"libcuda.so.1": [str(native)]})
        self.assertEqual(
            report["missing_libraries_of_unimported_packages"],
            {"librequired.so": [str(unrelated)]},
        )

    def test_no_shared_objects_does_not_require_ldd(self) -> None:
        status, report, _ = self.run_probe(
            "import fixturepkg\n", ldd_error=FileNotFoundError("ldd unavailable"),
        )

        self.assertEqual(status, 0)
        self.assertEqual(report["missing_shared_libraries"], {})

    def test_missing_or_empty_sources_cannot_report_a_complete_scan(self) -> None:
        for path in (self.root / "missing.py", self.site / "empty"):
            if path.suffix != ".py":
                path.mkdir()
            with self.subTest(path=path):
                status, report, _ = self.run_probe("import sys\n", extra=("--sources", str(path)))
                self.assertEqual(status, 1)
                self.assertEqual(report["scan_status"], "incomplete")
                self.assertIn(str(path), json.dumps(report["scan_errors"]))

    def test_missing_library_or_import_root_is_an_incomplete_scan(self) -> None:
        for flag in ("--ldd-roots", "--import-path"):
            with self.subTest(flag=flag):
                missing = self.root / "missing-root"
                status, report, _ = self.run_probe("import sys\n", extra=(flag, str(missing)))
                self.assertEqual(status, 1)
                self.assertIn(str(missing), json.dumps(report["scan_errors"]))

    def test_context_dependent_imports_are_reported_without_execution(self) -> None:
        self.write_package("fixturepkg/delayed.py", "raise AssertionError('must not be imported')\n")
        cases = (
            "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    import fixturepkg.delayed\n",
            "try:\n    import fixturepkg.delayed\nexcept ImportError:\n    pass\n",
            "def run():\n    import fixturepkg.delayed\n",
            "if False:\n    import fixturepkg.delayed\n",
        )
        for source in cases:
            with self.subTest(source=source):
                status, report, _ = self.run_probe(source)
                self.assertEqual(status, 0)
                self.assertEqual(report["import_failures"], {})
                deferred = report["imports_deferred"]["import fixturepkg.delayed"]
                self.assertEqual(deferred["imported_by"], [str(self.source)])
                self.assertTrue(deferred["locations"][0]["line"] > 0)
                self.assertTrue(deferred["locations"][0]["context"])

    def test_top_level_occurrence_is_checked_even_if_another_occurrence_is_deferred(self) -> None:
        status, report, _ = self.run_probe(
            "def run():\n    import fixturepkg.missing\nimport fixturepkg.missing\n"
        )
        self.assertEqual(status, 0)
        self.assertIn("import fixturepkg.missing", report["import_failures"])

    def test_explicit_import_path_supports_src_layout_without_running_launcher(self) -> None:
        src = self.root / "src"
        (src / "taskpkg").mkdir(parents=True)
        (src / "taskpkg" / "__init__.py").write_text("value = 7\n")
        status, report, _ = self.run_probe(
            "from taskpkg import value\n", extra=("--import-path", str(src)),
        )
        self.assertEqual(status, 0)
        self.assertEqual(report["import_failures"], {})
        self.assertEqual(report["modules_checked"], 1)

    def test_foreign_elf_is_reported_but_never_sent_to_ldd(self) -> None:
        native = self.write_package("fixturepkg/foreign.so")
        header = bytearray(native.read_bytes())
        header[18:20] = b"\xff\xff"  # distinct from the host ABI, no platform hardcoding
        native.write_bytes(header)
        status, report, _ = self.run_probe(
            "import fixturepkg\n", ldd_error=AssertionError("foreign ELF reached ldd"),
        )
        self.assertEqual(status, 0)
        self.assertIn(str(native), report["shared_objects_skipped"])
        self.assertEqual(report["ldd_errors"], [])

    def test_same_named_library_elsewhere_does_not_hide_a_loader_finding(self) -> None:
        native = self.write_package("fixturepkg/native.so")
        candidates = [
            self.write_package("extensions/first/bin/librequired.so"),
            self.write_package("extensions/second/bin/librequired.so"),
        ]
        status, report, output = self.run_probe(
            "import fixturepkg\n",
            ldd_stdout=f"{native}:\n\tlibrequired.so => not found\n",
        )
        self.assertEqual(status, 0)
        self.assertEqual(report["missing_shared_libraries"], {})
        self.assertEqual(report["found_under_scanned_roots"], {
            "librequired.so": {
                "candidates": [str(path) for path in candidates],
                "needed_by": [str(native)],
                "note": "loader path unverified",
            },
        })
        self.assertIn("1 found under scanned roots (loader path unverified)", output)
        self.assertNotIn("  librequired.so  (e.g.", output)

    def test_foreign_or_non_elf_namesakes_are_not_loader_candidates(self) -> None:
        native = self.write_package("fixturepkg/native.so")
        foreign = self.write_package("foreign/librequired.so")
        header = bytearray(foreign.read_bytes())
        header[18:20] = b"\xff\xff"
        foreign.write_bytes(header)
        non_elf = self.write_package("text/librequired.so")
        non_elf.write_text("not a shared object\n")
        status, report, _ = self.run_probe(
            "import fixturepkg\n",
            ldd_stdout=f"{native}:\n\tlibrequired.so => not found\n",
        )
        self.assertEqual(status, 0)
        self.assertEqual(report["found_under_scanned_roots"], {})
        self.assertEqual(report["missing_shared_libraries"], {"librequired.so": [str(native)]})
        self.assertIn(str(foreign), report["shared_objects_skipped"])
        self.assertIn(str(non_elf), report["shared_objects_skipped"])

    def test_found_candidates_do_not_clear_ldd_errors(self) -> None:
        native = self.write_package("fixturepkg/native.so")
        candidate = self.write_package("extensions/librequired.so")
        status, report, _ = self.run_probe(
            "import fixturepkg\n",
            ldd_stdout=f"{native}:\n\tlibrequired.so => not found\n",
            ldd_returncode=2, ldd_stderr="inspection failed",
        )
        self.assertEqual(status, 1)
        self.assertEqual(report["scan_status"], "incomplete")
        self.assertTrue(report["ldd_errors"])
        self.assertEqual(
            report["found_under_scanned_roots"]["librequired.so"]["candidates"],
            [str(candidate)],
        )

    def test_source_traversal_does_not_scan_nested_virtualenvs(self) -> None:
        sources = self.root / "sources"
        sources.mkdir()
        (sources / "entry.py").write_text("import sys\n")
        (sources / ".venv").mkdir()
        (sources / ".venv" / "broken.py").write_text("import (\n")
        status, report, _ = self.run_probe("", extra=("--sources", str(sources)))
        self.assertEqual(status, 0)
        self.assertEqual(report["source_files"], 1)

    def test_import_timeout_marks_scan_incomplete_instead_of_clearing_findings(self) -> None:
        self.write_package("fixturepkg/slow.py", "import time; time.sleep(1)\n")
        status, report, _ = self.run_probe(
            "import fixturepkg.slow\n", extra=("--timeout", "0.05"),
        )
        self.assertEqual(status, 1)
        self.assertEqual(report["scan_status"], "incomplete")
        self.assertIn("import fixturepkg.slow", json.dumps(report["scan_errors"]))

    def test_dynamic_imports_are_inventoried_without_executing_expressions(self) -> None:
        status, report, _ = self.run_probe(
            "import importlib\nimportlib.import_module('fixturepkg.missing')\n"
            "__import__(compute_module_name())\n"
        )
        self.assertEqual(status, 0)
        self.assertEqual(report["import_failures"], {})
        deferred = json.dumps(report["imports_deferred"])
        self.assertIn("fixturepkg.missing", deferred)
        self.assertIn("compute_module_name", deferred)

    def test_source_encoding_declaration_is_respected(self) -> None:
        source = self.root / "latin.py"
        source.write_bytes(b"# coding: latin-1\nfrom fixturepkg import caf\xe9\n")
        self.write_package("fixturepkg/__init__.py", "caf\u00e9 = 1\n")
        status, report, _ = self.run_probe("", extra=("--sources", str(source)))
        self.assertEqual(status, 0)
        self.assertEqual(report["import_failures"], {})
        self.assertEqual(report["modules_checked"], 1)

    def test_inventory_does_not_require_newer_interpreter_ast_features(self) -> None:
        older_ast = SimpleNamespace(**{
            name: value for name, value in vars(DRYRUN.ast).items()
            if name not in {"Match", "TryStar", "unparse"}
        })
        with mock.patch.object(DRYRUN, "ast", older_ast):
            status, report, _ = self.run_probe("import sys\n__import__(module_name)\n")
        self.assertEqual(status, 0)
        self.assertEqual(report["modules_checked"], 1)
        self.assertIn("module_name", json.dumps(report["imports_deferred"]))

    def test_future_directive_stays_valid_with_explicit_import_paths(self) -> None:
        status, report, _ = self.run_probe(
            "from __future__ import annotations\n", extra=("--import-path", str(self.site)),
        )
        self.assertEqual(status, 0)
        self.assertEqual(report["import_failures"], {})

    def test_unreadable_explicit_import_root_is_incomplete(self) -> None:
        denied = self.root / "denied"
        denied.mkdir()
        real_access = DRYRUN.os.access
        with mock.patch.object(DRYRUN.os, "access", side_effect=lambda path, mode: False if Path(path) == denied else real_access(path, mode)):
            status, report, _ = self.run_probe("import sys\n", extra=("--import-path", str(denied)))
        self.assertEqual(status, 1)
        self.assertEqual(report["scan_status"], "incomplete")
        self.assertIn(str(denied), json.dumps(report["scan_errors"]))


if __name__ == "__main__":
    unittest.main()
