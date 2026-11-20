from __future__ import annotations

import ast
import re
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SKILLS = ROOT / ".agents" / "skills"
PACKAGES = {path.name for path in SKILLS.iterdir() if path.is_dir()}
INLINE_MARKDOWN_LINK = re.compile(r"\[[^]]+\]\(([^)]+)\)")
REFERENCE_DEFINITION = re.compile(
    r"(?m)^[ \t]{0,3}\[[^]\n]+\]:[ \t]*"
    r"(?:(?:<([^>\n]+)>|([^\s\n]+))|"
    r"\n[ \t]{1,3}(?:<([^>\n]+)>|([^\s\n]+)))"
)
# Declared sibling dependencies are installed together; no arbitrary path escape is allowed.
SIBLING_DEPENDENCIES = {
    "rsi-task-runner": {"harbor-task-validator"},
    "cluster-rsi-task-runner": {"rsi-task-runner"},
    "science-task-agent": {"harbor-task-agent", "trajectory-auditor"},
    "rsi-proposal-interview": {"task-intake", "proposal-agent", "science-task-agent", "harbor-task-agent", "harbor-task-validator"},
}
SCIENCE_PYTHON_DEPENDENCIES = {
    "scripts/validate_public_science.py": {"yaml"},
    "scripts/legacy/validate_science_contract.py": {"yaml"},
    "tests/test_public_science_validator.py": {"yaml"},
    "tests/test_shared_skill_sync.py": {"pytest"},
    "tests/test_required_checks.py": {"pytest"},
    "tests/test_private_directory_permissions.py": {"pytest"},
    "tests/test_bulk_evidence.py": {"pytest"},
    "tests/test_model_judgment.py": {"pytest"},
    "tests/test_science_legacy_adapter.py": {"pytest", "yaml"},
}
URI_SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")


def markdown_link_targets(body: str) -> list[str]:
    targets = INLINE_MARKDOWN_LINK.findall(body)
    targets.extend(
        next(group for group in match if group)
        for match in REFERENCE_DEFINITION.findall(body)
    )
    return targets


def assert_markdown_links_portable(
    test_case: unittest.TestCase,
    skill: Path,
) -> None:
    skill = skill.resolve()
    for markdown in skill.rglob("*.md"):
        body = markdown.read_text(encoding="utf-8")
        for target in markdown_link_targets(body):
            if target.startswith("#") or URI_SCHEME.match(target):
                continue
            relative = target.split("#", 1)[0]
            if not relative:
                continue
            resolved = (markdown.parent / relative).resolve()
            allowed_roots = [skill]
            if skill.parent == SKILLS.resolve():
                allowed_roots.extend((SKILLS / name).resolve() for name in SIBLING_DEPENDENCIES.get(skill.name, ()))
            test_case.assertTrue(any(resolved.is_relative_to(root) for root in allowed_roots), (markdown, target))
            test_case.assertTrue(resolved.exists(), (markdown, target))


def assert_python_imports_portable(
    test_case: unittest.TestCase,
    skill: Path,
) -> None:
    skill = skill.resolve()
    for script in skill.rglob("*.py"):
        tree = ast.parse(script.read_text(encoding="utf-8"), filename=str(script))
        local_modules = {path.stem for path in script.parent.glob("*.py")}
        if skill == (SKILLS / "science-task-agent").resolve():
            local_modules.update(SCIENCE_PYTHON_DEPENDENCIES.get(script.relative_to(skill).as_posix(), ()))
        # Only cluster planners have the documented selected-Harness dependency.
        if script.name == "preflight_task.py" and skill.name in {"bluevela-multi-node-harbor-task-agent", "multi-node-harbor-task-agent", "cluster-harbor-task-validator", "cluster-rsi-task-runner"}:
            local_modules.add("rsi_harness")
        local_modules.update(
            path.name
            for path in script.parent.iterdir()
            if path.is_dir() and (path / "__init__.py").is_file()
        )
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported = [alias.name.split(".", 1)[0] for alias in node.names]
                for module in imported:
                    with test_case.subTest(script=script, module=module):
                        test_case.assertTrue(
                            module in sys.stdlib_module_names
                            or module in local_modules,
                            f"third-party import {module!r} in {script}",
                        )
                continue
            if not isinstance(node, ast.ImportFrom):
                continue
            if node.level == 0:
                module = (node.module or "").split(".", 1)[0]
                with test_case.subTest(script=script, module=module):
                    test_case.assertTrue(
                        module in sys.stdlib_module_names or module in local_modules,
                        f"third-party import {module!r} in {script}",
                    )
                continue

            package = script.parent
            test_case.assertTrue(
                (package / "__init__.py").is_file(),
                f"relative import in non-package script {script}",
            )
            base = package
            for _ in range(node.level - 1):
                base = base.parent
                test_case.assertTrue(
                    (base / "__init__.py").is_file(),
                    f"relative import crosses non-package boundary in {script}",
                )
            target = base.joinpath(*(node.module or "").split("."))
            resolved = target.resolve()
            test_case.assertTrue(
                resolved.is_relative_to(skill),
                f"relative import escapes skill root in {script}: {node.module!r}",
            )
            if node.module:
                test_case.assertTrue(
                    target.with_suffix(".py").is_file()
                    or (target / "__init__.py").is_file(),
                    f"relative import target is not bundled in {skill}: {node.module!r}",
                )


class SkillPortabilityContract(unittest.TestCase):


    def test_all_markdown_links_stay_inside_each_skill(self) -> None:
        for name in PACKAGES:
            with self.subTest(name=name):
                assert_markdown_links_portable(self, SKILLS / name)

    def test_reference_style_link_cannot_escape_skill(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            skill = root / "skills" / "example"
            skill.mkdir(parents=True)
            (root / "outside.md").write_text("outside\n", encoding="utf-8")
            (skill / "SKILL.md").write_text(
                "[outside][ref]\n\n[ref]: ../../outside.md\n",
                encoding="utf-8",
            )

            with self.assertRaises(AssertionError):
                assert_markdown_links_portable(self, skill)

    def test_multiline_reference_style_link_cannot_escape_skill(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            skill = root / "skills" / "example"
            skill.mkdir(parents=True)
            (root / "outside.md").write_text("outside\n", encoding="utf-8")
            (skill / "SKILL.md").write_text(
                "[outside][ref]\n\n[ref]:\n  ../../outside.md\n",
                encoding="utf-8",
            )

            with self.assertRaises(AssertionError):
                assert_markdown_links_portable(self, skill)

    def test_reference_definition_does_not_consume_a_later_paragraph(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            skill = Path(temporary) / "skill"
            skill.mkdir()
            (skill / "SKILL.md").write_text(
                "[text][ref]\n\n[ref]:\n\n  ../../outside.md\n",
                encoding="utf-8",
            )

            assert_markdown_links_portable(self, skill)

    def test_reference_style_external_url_and_anchor_remain_allowed(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            skill = Path(temporary) / "skill"
            skill.mkdir()
            (skill / "SKILL.md").write_text(
                "[external inline](https://example.com/inline) and "
                "[same document inline](#section)\n\n"
                "[external][url] and [same document][anchor]\n\n"
                "[url]: https://example.com/reference\n"
                "[anchor]: #section\n",
                encoding="utf-8",
            )

            assert_markdown_links_portable(self, skill)

    def test_python_scripts_use_only_standard_library_and_bundled_imports(self) -> None:
        for name in PACKAGES:
            assert_python_imports_portable(self, SKILLS / name)

    def test_in_root_package_relative_import_is_portable(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            skill = Path(temporary) / "skill"
            package = skill / "scripts" / "package"
            package.mkdir(parents=True)
            (package / "__init__.py").write_text("", encoding="utf-8")
            (package / "helper.py").write_text("VALUE = 1\n", encoding="utf-8")
            (package / "main.py").write_text(
                "from .helper import VALUE\n", encoding="utf-8"
            )

            assert_python_imports_portable(self, skill)

    def test_relative_import_cannot_escape_skill_root(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            skill = root / "skill"
            package = skill / "scripts" / "package"
            package.mkdir(parents=True)
            (skill / "scripts" / "__init__.py").write_text("", encoding="utf-8")
            (package / "__init__.py").write_text("", encoding="utf-8")
            (root / "outside.py").write_text("VALUE = 1\n", encoding="utf-8")
            (package / "main.py").write_text(
                "from ....outside import VALUE\n", encoding="utf-8"
            )

            with self.assertRaises(AssertionError):
                assert_python_imports_portable(self, skill)

    def test_relative_import_is_forbidden_from_non_package_script(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            skill = Path(temporary) / "skill"
            scripts = skill / "scripts"
            scripts.mkdir(parents=True)
            (scripts / "helper.py").write_text("VALUE = 1\n", encoding="utf-8")
            (scripts / "main.py").write_text(
                "from .helper import VALUE\n", encoding="utf-8"
            )

            with self.assertRaises(AssertionError):
                assert_python_imports_portable(self, skill)


if __name__ == "__main__":
    unittest.main(verbosity=2)
