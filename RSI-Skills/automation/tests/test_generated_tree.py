from __future__ import annotations

import errno
import hashlib
import json
import os
import shutil
import socket
import stat
import subprocess
from pathlib import Path
from dataclasses import replace

import pytest

import automation.discussion_task.generated_tree as generated_tree_module
from automation.discussion_task.generated_tree import (
    AssemblyManifest,
    BUNDLED_SKILLS,
    CLUSTER_BUNDLED_SKILLS,
    manifest_skill_hashes,
    GeneratedTreeError,
    assemble_repository,
    preflight_repository_assembly,
    repository_name,
    task_tree_hash,
    validate_generated_tree,
    validate_generated_tree_hash,
)

from automation.discussion_task.models import (
    Approval,
    Confirmation,
    FinalStatus,
    Phase,
    Publication,
    PublicRevision,
    Skills,
    Source,
    TaskState,
)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
REQUIRED_FILES = {
    "task.toml": b"version = '1'\n",
    "instruction.md": b"Complete the task.\n",
    "README.md": b"# Task package\n",
    "environment/Dockerfile": b"FROM scratch\n",
    "tests/test.sh": b"#!/bin/sh\nexit 0\n",
    "solution/solve.sh": b"#!/bin/sh\nexit 0\n",
}


def make_output(root: Path, slug: str = "safe-task") -> Path:
    output = root / "output"
    task = output / slug
    for relative, body in REQUIRED_FILES.items():
        target = task / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(body)
    (task / "tests/test.sh").chmod(0o751)
    (task / "solution/solve.sh").chmod(0o750)
    return output


def test_generated_tree_accepts_github_safe_slug_with_more_than_three_tokens(
    tmp_path: Path,
) -> None:
    slug = "search-r1-rollout-reward"
    output = make_output(tmp_path, slug)

    validate_generated_tree(output, slug)
    assert repository_name(slug, 33) == "search-r1-rollout-reward-d33"


def test_generated_tree_ignores_directories_that_git_will_not_preserve(
    tmp_path: Path,
) -> None:
    output = make_output(tmp_path)
    empty = output / "safe-task/runtime/cache"
    empty.mkdir(parents=True)

    _, with_empty = validate_generated_tree_hash(output, "safe-task")
    empty.rmdir()
    empty.parent.rmdir()
    _, without_empty = validate_generated_tree_hash(output, "safe-task")

    assert with_empty == without_empty


def make_verified_private_corpus(root: Path) -> None:
    shutil.copytree(
        PROJECT_ROOT / "automation/codex-home",
        root / "automation/codex-home",
    )
    shutil.copytree(
        PROJECT_ROOT / "automation/prompts",
        root / "automation/prompts",
    )
    shutil.copytree(
        PROJECT_ROOT / ".agents/skills/harbor-task-agent",
        root / ".agents/skills/harbor-task-agent",
    )
    shutil.copytree(PROJECT_ROOT / ".agents/skills/task-validation", root / ".agents/skills/task-validation")
    for name in BUNDLED_SKILLS:
        shutil.copytree(
            PROJECT_ROOT / ".agents/skills" / name,
            root / ".agents/skills" / name,
        )
    shutil.copytree(
        PROJECT_ROOT / "automation/schemas",
        root / "automation/schemas",
    )


def make_public_project(root: Path) -> Path:
    harness = root / "RSI-Harness"
    (harness / "src/rsi_harness").mkdir(parents=True)
    (harness / "logs/runs/old-run").mkdir(parents=True)
    (harness / ".venv/bin").mkdir(parents=True)
    (harness / "pyproject.toml").write_text("[project]\nname = 'rsi-harness'\n")
    (harness / "uv.lock").write_text("version = 1\n")
    (harness / "README.md").write_text("# RSI-Harness\n")
    (harness / "src/rsi_harness/__init__.py").write_text("__version__ = 'test'\n")
    (harness / "logs/runs/.gitkeep").write_bytes(b"")
    (harness / "logs/runs/old-run/final_result.json").write_text("{}\n")
    (harness / ".venv/bin/python").write_text("generated environment\n")
    return root


def make_legacy_manifest(
    repository: Path, state: TaskState, manifest: AssemblyManifest, *, schema: int = 1,
) -> AssemblyManifest:
    """Model persisted packages from before the cluster skill rename."""
    assert schema in {1, 2}
    provenance = json.loads(manifest.provenance_bytes)
    if schema == 1:
        for name in CLUSTER_BUNDLED_SKILLS:
            shutil.rmtree(repository / ".agents/skills" / name)
        provenance.pop("bundle_hashes")
    else:
        for current, legacy in zip(CLUSTER_BUNDLED_SKILLS, generated_tree_module.LEGACY_CLUSTER_BUNDLED_SKILLS):
            (repository / ".agents/skills" / current).rename(repository / ".agents/skills" / legacy)
            provenance["bundle_hashes"][legacy] = provenance["bundle_hashes"].pop(current)
    provenance["schema"] = schema
    body = (json.dumps(provenance, sort_keys=True, indent=2) + "\n").encode()
    readme = generated_tree_module._readme(manifest.slug, state.source.discussion_url, sandbox=False, schema=schema)
    (repository / ".rsi/provenance.json").write_bytes(body)
    (repository / "README.md").write_bytes(readme)
    return replace(
        manifest,
        schema=schema,
        cluster_validator_tree_sha256=None if schema == 1 else manifest.cluster_validator_tree_sha256,
        cluster_runner_tree_sha256=None if schema == 1 else manifest.cluster_runner_tree_sha256,
        provenance_bytes=body,
        readme_bytes=readme,
    )


def successful_state(*, repository_id: str | None = None) -> TaskState:
    return TaskState(
        schema=1,
        source=Source(
            repository="OpenRSI-Foundation/OpenRSI-Index",
            discussion_number=128,
            discussion_node_id="D_kw128",
            discussion_url="https://github.com/OpenRSI-Foundation/OpenRSI-Index/discussions/128",
            author_login="author",
            author_id=42,
        ),
        proposal=Approval("a" * 64, "Strong Accept", "DC_review"),
        skills=Skills("OpenRSI-Foundation/RSI-Skills", "b" * 40),
        public=PublicRevision("OpenRSI-Foundation/OpenRSI-Index", "e" * 40),
        phase=Phase.PUBLISHING,
        result=FinalStatus.PASS,
        processed_comment_ids=("DC_task", "DC_confirm"),
        confirmation=Confirmation(2, "c" * 64, "DC_confirm"),
        publication=Publication(None, repository_id, None, None),
    )


@pytest.mark.parametrize(
    "slug",
    [
        "/absolute-task",
        "../escaping-task",
        "safe/../escaping-task",
        r"safe\task",
        "safe//task",
        "Safe-Task",
        "safe_task",
        "safe-task-",
        "-safe-task",
        "a" * 64,
    ],
)
def test_validation_rejects_absolute_escaping_backslash_and_ambiguous_slugs(
    tmp_path: Path, slug: str
) -> None:
    output = make_output(tmp_path)
    with pytest.raises(GeneratedTreeError):
        validate_generated_tree(output, slug)


def test_validation_requires_exactly_one_slug_and_no_files_outside_it(tmp_path: Path) -> None:
    output = make_output(tmp_path)
    (output / "outside.txt").write_text("not part of the task")
    with pytest.raises(GeneratedTreeError, match="exactly one task directory"):
        validate_generated_tree(output, "safe-task")

    (output / "outside.txt").unlink()
    make_output(tmp_path, "second-task")
    with pytest.raises(GeneratedTreeError, match="exactly one task directory"):
        validate_generated_tree(output, "safe-task")


@pytest.mark.parametrize("relative", sorted(REQUIRED_FILES))
def test_validation_requires_every_harbor_task_path(tmp_path: Path, relative: str) -> None:
    output = make_output(tmp_path)
    (output / "safe-task" / relative).unlink()
    with pytest.raises(GeneratedTreeError, match="required task file"):
        validate_generated_tree(output, "safe-task")


@pytest.mark.parametrize("boundary", ["generated-tree", "assembly"])
def test_generated_task_allows_controller_text_as_ordinary_task_content(
    tmp_path: Path,
    boundary: str,
) -> None:
    output = make_output(tmp_path)
    marker = b"rsi-controller:assumptions-result-sha256=" + b"f" * 64
    (output / "safe-task/instruction.md").write_bytes(
        b"Complete the task.\n" + marker + b"\n"
    )

    if boundary == "generated-tree":
        validate_generated_tree(output, "safe-task")
    else:
        preflight_repository_assembly(
            output,
            "safe-task",
            PROJECT_ROOT,
            tmp_path / "repository",
            public_project_root=make_public_project(tmp_path / "public"),
            state=successful_state(),
            static_validation="PASS",
            compiler_validation="PASS",
            validation_attestation_sha256="d" * 64,
            initial_review_decision="PASS",
            rereview_decision=None,
            correction_count=0,
        )


def test_generated_task_rejects_private_controller_sidecar_name(
    tmp_path: Path,
) -> None:
    output = make_output(tmp_path)
    (output / "safe-task/assumptions-result-binding.json").write_text(
        "{}\n",
        encoding="utf-8",
    )

    with pytest.raises(GeneratedTreeError, match="private controller material"):
        validate_generated_tree(output, "safe-task")


def test_validation_rejects_symlinks_and_hardlinks(tmp_path: Path) -> None:
    output = make_output(tmp_path)
    task = output / "safe-task"
    (task / "unsafe-link").symlink_to("README.md")
    with pytest.raises(GeneratedTreeError, match="regular files and directories"):
        validate_generated_tree(output, "safe-task")

    (task / "unsafe-link").unlink()
    os.link(task / "README.md", task / "hard-link")
    with pytest.raises(GeneratedTreeError, match="hard links"):
        validate_generated_tree(output, "safe-task")


def test_validation_rejects_fifo_and_socket_files(tmp_path: Path) -> None:
    output = make_output(tmp_path)
    special = output / "safe-task" / "special"
    os.mkfifo(special)
    with pytest.raises(GeneratedTreeError, match="regular files and directories"):
        validate_generated_tree(output, "safe-task")

    special.unlink()
    unix_socket = socket.socket(socket.AF_UNIX)
    try:
        unix_socket.bind(str(special))
        with pytest.raises(GeneratedTreeError, match="regular files and directories"):
            validate_generated_tree(output, "safe-task")
    finally:
        unix_socket.close()


def test_validation_rejects_device_files_when_platform_allows_fixture(tmp_path: Path) -> None:
    output = make_output(tmp_path)
    special = output / "safe-task" / "device"
    try:
        os.mknod(special, stat.S_IFCHR | 0o600, os.makedev(1, 3))
    except AttributeError:
        pytest.skip("creating a device fixture is unsupported on this platform")
    except OSError as error:
        unsupported = {
            errno.EACCES,
            errno.EPERM,
            errno.ENOSYS,
            getattr(errno, "ENOTSUP", errno.EOPNOTSUPP),
            errno.EOPNOTSUPP,
        }
        if error.errno in unsupported:
            pytest.skip("creating a device fixture requires platform/filesystem support")
        raise
    with pytest.raises(GeneratedTreeError, match="regular files and directories"):
        validate_generated_tree(output, "safe-task")


@pytest.mark.parametrize(
    "name",
    [
        r"back\slash",
        "inner space",
        "trailing-space ",
        "trailing-dot.",
        "e\u0301",
        "Straße",
        ".GIT",
        ".git.",
        "git~1",
        ".git~1",
        "CON",
        "con.txt",
        "AUX.log",
        "NUL",
        "COM1.cfg",
        "LPT9.txt",
    ],
)
def test_validation_rejects_ambiguous_entry_names(tmp_path: Path, name: str) -> None:
    output = make_output(tmp_path)
    (output / "safe-task" / name).write_text("unsafe name")
    with pytest.raises(GeneratedTreeError, match="unsafe path component"):
        validate_generated_tree(output, "safe-task")


@pytest.mark.parametrize(
    ("first", "second"),
    [("README.md", "readme.md"), ("File.TXT", "file.txt")],
)
def test_validation_rejects_casefold_collisions_within_a_directory(
    tmp_path: Path, first: str, second: str
) -> None:
    output = make_output(tmp_path)
    directory = output / "safe-task/collision"
    directory.mkdir()
    (directory / first).write_text("first")
    (directory / second).write_text("second")
    with pytest.raises(GeneratedTreeError, match="case-insensitive path collision"):
        validate_generated_tree(output, "safe-task")


def test_validation_rejects_a_symlinked_output_or_task_root(tmp_path: Path) -> None:
    real_output = make_output(tmp_path / "real")
    linked_output = tmp_path / "linked-output"
    linked_output.symlink_to(real_output, target_is_directory=True)
    with pytest.raises(GeneratedTreeError, match="regular directory"):
        validate_generated_tree(linked_output, "safe-task")

    task = real_output / "safe-task"
    moved = real_output / "moved-task"
    task.rename(moved)
    task.symlink_to(moved, target_is_directory=True)
    with pytest.raises(GeneratedTreeError, match="regular files and directories"):
        validate_generated_tree(real_output, "safe-task")


def test_tree_hash_is_exact_and_changes_with_path_mode_size_or_bytes(tmp_path: Path) -> None:
    task = tmp_path / "task"
    (task / "bin").mkdir(parents=True)
    (task / "a.txt").write_bytes(b"alpha")
    (task / "bin/run.sh").write_bytes(b"#!/bin/sh\n")
    task.chmod(0o755)
    (task / "bin").chmod(0o711)
    (task / "a.txt").chmod(0o640)
    (task / "bin/run.sh").chmod(0o751)

    expected = hashlib.sha256()
    for mode, relative, body in (
        ("100644", "a.txt", b"alpha"),
        ("40000", "bin", b""),
        ("100755", "bin/run.sh", b"#!/bin/sh\n"),
    ):
        expected.update(mode.encode("ascii"))
        expected.update(b"\0")
        expected.update(relative.encode("utf-8"))
        expected.update(b"\0")
        expected.update(str(len(body)).encode("ascii"))
        expected.update(b"\0")
        expected.update(body)

    assert task_tree_hash(task) == expected.hexdigest()
    original = task_tree_hash(task)

    (task / "a.txt").write_bytes(b"alphb")
    assert task_tree_hash(task) != original
    (task / "a.txt").write_bytes(b"alpha!")
    assert task_tree_hash(task) != original
    (task / "a.txt").write_bytes(b"alpha")
    (task / "a.txt").chmod(0o600)
    assert task_tree_hash(task) == original
    (task / "a.txt").chmod(0o700)
    assert task_tree_hash(task) != original
    (task / "a.txt").chmod(0o640)
    (task / "a.txt").rename(task / "b.txt")
    assert task_tree_hash(task) != original


def run_git(*arguments: str, cwd: Path) -> None:
    subprocess.run(
        ("git", *arguments),
        cwd=cwd,
        check=True,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
    )


def git_output(*arguments: str, cwd: Path) -> str:
    return subprocess.run(
        ("git", *arguments),
        cwd=cwd,
        check=True,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
    ).stdout


def test_tree_hash_uses_only_modes_preserved_by_real_git_commit_and_clone(
    tmp_path: Path,
) -> None:
    output = make_output(tmp_path)
    task = output / "safe-task"
    (task / "instruction.md").chmod(0o604)
    (task / "environment").chmod(0o701)
    (task / "tests/test.sh").chmod(0o751)
    (task / "solution/solve.sh").chmod(0o710)
    before_modes = {
        relative: stat.S_IMODE((task / relative).stat().st_mode)
        for relative in ("instruction.md", "environment", "tests/test.sh", "solution/solve.sh")
    }
    before_hash = task_tree_hash(task)

    repository = tmp_path / "git-source"
    repository.mkdir()
    copied_task = repository / "safe-task"
    shutil.copytree(task, copied_task)
    run_git("init", "--initial-branch=main", cwd=repository)
    run_git("add", "--all", cwd=repository)
    run_git(
        "-c",
        "user.name=RSI Task Test",
        "-c",
        "user.email=test@rsi-index.invalid",
        "commit",
        "--message",
        "test fixture",
        cwd=repository,
    )
    clone = tmp_path / "git-clone"
    run_git("clone", "--no-local", str(repository), str(clone), cwd=tmp_path)

    assert task_tree_hash(clone / "safe-task") == before_hash
    after_modes = {
        relative: stat.S_IMODE((clone / "safe-task" / relative).stat().st_mode)
        for relative in before_modes
    }
    assert after_modes != before_modes


@pytest.mark.parametrize(
    ("source_mode", "expected_git_mode"),
    [(0o601, "100644"), (0o610, "100644"), (0o700, "100755")],
)
def test_tree_hash_matches_real_git_owner_execute_classification(
    tmp_path: Path,
    source_mode: int,
    expected_git_mode: str,
) -> None:
    output = make_output(tmp_path)
    task = output / "safe-task"
    target = task / "instruction.md"
    target.chmod(source_mode)
    source_hash = task_tree_hash(task)

    repository = tmp_path / "git-source"
    repository.mkdir()
    shutil.copytree(task, repository / "safe-task")
    run_git("init", "--initial-branch=main", cwd=repository)
    run_git("add", "--all", cwd=repository)

    stage = git_output(
        "ls-files", "--stage", "--", "safe-task/instruction.md", cwd=repository
    ).split()
    assert stage[0] == expected_git_mode
    assert stage[2:] == ["0", "safe-task/instruction.md"]

    run_git(
        "-c",
        "user.name=RSI Task Test",
        "-c",
        "user.email=test@rsi-index.invalid",
        "commit",
        "--message",
        "mode fixture",
        cwd=repository,
    )
    clone = tmp_path / "git-clone"
    run_git("clone", "--no-local", str(repository), str(clone), cwd=tmp_path)

    assert task_tree_hash(clone / "safe-task") == source_hash
    cloned_mode = stat.S_IMODE((clone / "safe-task/instruction.md").stat().st_mode)
    assert bool(cloned_mode & stat.S_IXUSR) is (expected_git_mode == "100755")


def test_tree_hash_rejects_empty_directories_that_git_cannot_preserve(
    tmp_path: Path,
) -> None:
    task = tmp_path / "task"
    (task / "empty").mkdir(parents=True)

    with pytest.raises(GeneratedTreeError, match="empty Git-unpreserved directory"):
        task_tree_hash(task)


def test_hash_rejects_a_file_mutated_during_streaming(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    task = tmp_path / "task"
    task.mkdir()
    target = task / "payload.bin"
    target.write_bytes(b"a" * (2 * 1024 * 1024))
    original = target.stat()
    real_read = generated_tree_module.os.read
    mutated = False

    def mutate_then_read(descriptor: int, size: int) -> bytes:
        nonlocal mutated
        if not mutated:
            mutated = True
            target.write_bytes(b"b" * (2 * 1024 * 1024))
            # Same-size writes may share a filesystem timestamp tick. Make the
            # metadata mutation this regression exercises observable reliably.
            os.utime(target, ns=(original.st_atime_ns, original.st_mtime_ns + 1_000_000_000))
        return real_read(descriptor, size)

    monkeypatch.setattr(generated_tree_module.os, "read", mutate_then_read)
    with pytest.raises(GeneratedTreeError, match="changed while it was being inspected"):
        task_tree_hash(task)


@pytest.mark.parametrize(
    ("slug", "number", "expected"),
    [
        ("safe-task", 1, "safe-task-d1"),
        ("abc123", 128, "abc123-d128"),
        ("a-b-c", 999999, "a-b-c-d999999"),
    ],
)
def test_repository_name_is_lowercase_github_safe_and_scoped_to_discussion(
    slug: str, number: int, expected: str
) -> None:
    assert repository_name(slug, number) == expected


@pytest.mark.parametrize(
    ("slug", "number"),
    [
        ("../task", 1),
        ("Task", 1),
        ("task.name", 1),
        (r"task\name", 1),
        ("a" * 64, 1),
        ("task", 0),
        ("task", -1),
        ("task", True),
        ("task", "128"),
    ],
)
def test_repository_name_rejects_unsafe_or_overlong_inputs(slug: str, number: object) -> None:
    with pytest.raises(ValueError):
        repository_name(slug, number)  # type: ignore[arg-type]


def tree_snapshot(root: Path) -> dict[str, tuple[int, bytes | None]]:
    result: dict[str, tuple[int, bytes | None]] = {}
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root).as_posix()
        metadata = path.lstat()
        result[relative] = (
            stat.S_IMODE(metadata.st_mode),
            path.read_bytes() if stat.S_ISREG(metadata.st_mode) else None,
        )
    return result


@pytest.mark.parametrize("over_budget", [False, True])
def test_assembly_preserves_task_and_validator_and_writes_only_public_support_files(
    tmp_path: Path, over_budget: bool,
) -> None:
    output = make_output(tmp_path)
    source_task = output / "safe-task"
    if over_budget:
        (source_task / "OVER_BUDGET.flag").touch()
    # Science operator support must survive assembly without entering Work.
    audit = source_task / "operator/trajectory-auditor"
    shutil.copytree(PROJECT_ROOT / ".agents/skills/trajectory-auditor", audit,
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    source_snapshot = tree_snapshot(source_task)
    validator = PROJECT_ROOT / ".agents/skills/harbor-task-validator"
    validator_snapshot = tree_snapshot(validator)
    runner = PROJECT_ROOT / ".agents/skills/rsi-task-runner"
    runner_snapshot = tree_snapshot(runner)
    public_project = make_public_project(tmp_path / "public")
    destination = tmp_path / "repository"

    manifest = assemble_repository(
        output,
        "safe-task",
        PROJECT_ROOT,
        destination,
        public_project_root=public_project,
        state=successful_state(),
        static_validation="PASS",
        compiler_validation="PASS",
        validation_attestation_sha256="d" * 64,
        initial_review_decision="PASS",
        rereview_decision=None,
        correction_count=0,
    )

    assert isinstance(manifest, AssemblyManifest)
    assert manifest.repository_root == destination
    assert manifest.slug == "safe-task"
    assert tree_snapshot(source_task) == source_snapshot
    assert tree_snapshot(destination / "safe-task") == source_snapshot
    assert (destination / "safe-task/OVER_BUDGET.flag").exists() is over_budget
    assert tree_snapshot(destination / ".agents/skills/harbor-task-validator") == validator_snapshot
    assert tree_snapshot(destination / ".agents/skills/rsi-task-runner") == runner_snapshot
    assert {path.name for path in destination.iterdir()} == {
        "safe-task",
        "RSI-Harness",
        ".agents",
        ".claude",
        ".rsi",
        "README.md",
    }
    assert manifest.schema == 3
    assert {path.name for path in (destination / ".agents/skills").iterdir()} == set(
        BUNDLED_SKILLS
    )
    for name, digest in manifest_skill_hashes(manifest).items():
        original = PROJECT_ROOT / ".agents/skills" / name
        published = destination / ".agents/skills" / name
        assert tree_snapshot(published) == tree_snapshot(original)
        assert task_tree_hash(published) == digest
    assert (destination / "RSI-Harness/pyproject.toml").is_file()
    assert (destination / "RSI-Harness/src/rsi_harness/__init__.py").is_file()
    assert (destination / "RSI-Harness/logs/runs/.gitkeep").is_file()
    assert not (destination / "RSI-Harness/logs/runs/old-run").exists()
    assert not (destination / "RSI-Harness/.venv").exists()
    links = [path for path in destination.rglob("*") if path.is_symlink()]
    assert links == [destination / ".claude/skills"]
    assert links[0].readlink() == Path("../.agents/skills")

    expected_tree_hash = task_tree_hash(source_task)
    provenance_path = destination / ".rsi/provenance.json"
    provenance_bytes = provenance_path.read_bytes()
    assert manifest.provenance_bytes == provenance_bytes
    assert provenance_bytes.endswith(b"\n")
    assert provenance_bytes == (
        json.dumps(json.loads(provenance_bytes), sort_keys=True, indent=2, ensure_ascii=False).encode()
        + b"\n"
    )
    assert json.loads(provenance_bytes) == {
        "compiler_validation": "PASS",
        "confirmation_sha256": "c" * 64,
        "correction_count": 0,
        "final_status": "PASS",
        "initial_review_decision": "PASS",
        "proposal_sha256": "a" * 64,
        "public_commit": "e" * 40,
        "rereview_decision": None,
        "schema": 3,
        "bundle_hashes": {
            **manifest_skill_hashes(manifest),
            "RSI-Harness": manifest.harness_tree_sha256,
        },
        "skills_commit": "b" * 40,
        "source": {
            "discussion_node_id": "D_kw128",
            "discussion_number": 128,
            "discussion_url": "https://github.com/OpenRSI-Foundation/OpenRSI-Index/discussions/128",
        },
        "static_validation": "PASS",
        "task_tree_sha256": expected_tree_hash,
        "validation_attestation_sha256": "d" * 64,
    }
    assert b"RSI-Skills" not in provenance_bytes
    assert b"harbor-task-agent" not in provenance_bytes

    readme = (destination / "README.md").read_text(encoding="utf-8")
    assert manifest.readme_bytes == readme.encode()
    assert manifest.task_tree_sha256 == expected_tree_hash
    assert manifest.validator_tree_sha256 == task_tree_hash(validator)
    assert manifest.runner_tree_sha256 == task_tree_hash(runner)
    assert manifest.harness_tree_sha256 == task_tree_hash(destination / "RSI-Harness")
    assert "$harbor-task-validator ./safe-task" in readme
    assert "$rsi-task-runner" in readme
    assert "$cluster-harbor-task-validator ./safe-task" in readme
    assert "$cluster-rsi-task-runner" in readme
    assert "single-node allocation" in readme
    assert "must have access" in readme
    assert "compute resources declared" in readme
    assert "task.toml" in readme
    assert "Validate the task" in readme
    assert "real environment" in readme
    assert "Run the task" in readme
    assert "bundled read-only `RSI-Harness`" in readme
    assert readme.index("$harbor-task-validator") < readme.index("$rsi-task-runner")
    assert successful_state().source.discussion_url in readme
    assert "NOT RUN" not in readme
    assert "pending" not in readme.casefold()
    assert "--sandbox-policy" not in readme
    assert "operator-policy.toml" not in readme


def test_readme_names_the_sandbox_policy_only_for_a_sandbox_task(
    tmp_path: Path,
) -> None:
    output = make_output(tmp_path)
    (output / "safe-task/task.toml").write_text(
        "[metadata.rsi_harness.sandbox]\nversion = 2\n"
        "[metadata.rsi_harness.sandbox.environments.judge]\nnetwork = ['none']\n"
    )

    preflight = preflight_repository_assembly(
        output,
        "safe-task",
        PROJECT_ROOT,
        tmp_path / "repository",
        public_project_root=make_public_project(tmp_path / "public"),
        state=successful_state(),
        static_validation="PASS",
        compiler_validation="PASS",
        validation_attestation_sha256="d" * 64,
        initial_review_decision="PASS",
        rereview_decision=None,
        correction_count=0,
    )

    readme = preflight.readme_bytes.decode()
    assert "`--sandbox-policy`" in readme
    assert 'backend = "e2b"' in readme and '"daytona"' in readme
    assert "not a cluster" not in readme
    assert "`./safe-task/operator-policy.toml`" in readme
    assert readme.index("--sandbox-policy") < readme.index("$harbor-task-validator")


@pytest.mark.parametrize("skill", BUNDLED_SKILLS)
def test_mutation_free_assembly_preflight_rejects_incomplete_validator(
    tmp_path: Path,
    skill: str,
) -> None:
    output = make_output(tmp_path)
    private_root = tmp_path / "private"
    make_verified_private_corpus(private_root)
    (private_root / ".agents/skills" / skill / "SKILL.md").unlink()
    destination = tmp_path / "repository"
    with pytest.raises(GeneratedTreeError, match="skill is incomplete"):
        preflight_repository_assembly(
            output,
            "safe-task",
            private_root,
            destination,
            public_project_root=make_public_project(tmp_path / "public"),
            state=successful_state(),
            static_validation="PASS",
            compiler_validation="PASS",
            validation_attestation_sha256="d" * 64,
            initial_review_decision="PASS",
            rereview_decision=None,
            correction_count=0,
        )
    assert not destination.exists()


@pytest.mark.parametrize("skill", BUNDLED_SKILLS)
def test_assembly_rejects_unsafe_validator_entries_without_creating_destination(
    tmp_path: Path,
    skill: str,
) -> None:
    output = make_output(tmp_path)
    private_root = tmp_path / "private"
    make_verified_private_corpus(private_root)
    validator = private_root / ".agents/skills" / skill
    (validator / "unsafe").symlink_to("SKILL.md")
    destination = tmp_path / "repository"

    with pytest.raises(GeneratedTreeError, match="regular files and directories"):
        assemble_repository(
            output,
            "safe-task",
            private_root,
            destination,
            public_project_root=make_public_project(tmp_path / "public"),
            state=successful_state(),
            static_validation="PASS",
            compiler_validation="PASS",
            validation_attestation_sha256="d" * 64,
            initial_review_decision="PASS",
            rereview_decision=None,
            correction_count=0,
        )
    assert not destination.exists()


def test_assembly_removes_its_partial_staging_directory_after_copy_failure(
    tmp_path: Path,
) -> None:
    output = make_output(tmp_path)
    private_root = tmp_path / "private"
    make_verified_private_corpus(private_root)
    validator = private_root / ".agents/skills/harbor-task-validator"
    unreadable = validator / "scripts/preflight_task.py"
    unreadable.chmod(0)
    destination = tmp_path / "repository"

    try:
        with pytest.raises(GeneratedTreeError):
            assemble_repository(
                output,
                "safe-task",
                private_root,
                destination,
                public_project_root=make_public_project(tmp_path / "public"),
                state=successful_state(),
                static_validation="PASS",
                compiler_validation="PASS",
                validation_attestation_sha256="d" * 64,
                initial_review_decision="PASS",
                rereview_decision=None,
                correction_count=0,
            )
    finally:
        unreadable.chmod(0o600)
    assert not destination.exists()
    assert not list(tmp_path.glob(".rsi-assemble-*"))


def test_assembly_sanitizes_support_file_errors_and_removes_staging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    output = make_output(tmp_path)
    destination = tmp_path / "repository"
    private_text = "private skill content must not enter an exception"

    def explode(*_: object, **__: object) -> None:
        raise OSError(private_text)

    monkeypatch.setattr(generated_tree_module.os, "symlink", explode)
    with pytest.raises(GeneratedTreeError) as caught:
        assemble_repository(
            output,
            "safe-task",
            PROJECT_ROOT,
            destination,
            public_project_root=make_public_project(tmp_path / "public"),
            state=successful_state(),
            static_validation="PASS",
            compiler_validation="PASS",
            validation_attestation_sha256="d" * 64,
            initial_review_decision="PASS",
            rereview_decision=None,
            correction_count=0,
        )
    assert private_text not in repr(caught.value) + str(caught.value)
    assert caught.value.__cause__ is None
    assert not destination.exists()
    assert not list(tmp_path.glob(".rsi-assemble-*"))


def test_assembly_rejects_source_mutation_during_copy_and_leaves_no_repository(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    output = make_output(tmp_path)
    source = output / "safe-task/README.md"
    destination = tmp_path / "repository"
    real_write = generated_tree_module.os.write
    mutated = False

    def write_then_mutate(descriptor: int, value: object) -> int:
        nonlocal mutated
        written = real_write(descriptor, value)
        if not mutated:
            mutated = True
            source.write_bytes(b"mutated during the anchored copy\n")
        return written

    monkeypatch.setattr(generated_tree_module.os, "write", write_then_mutate)
    with pytest.raises(GeneratedTreeError, match="changed while it was being inspected"):
        assemble_repository(
            output,
            "safe-task",
            PROJECT_ROOT,
            destination,
            public_project_root=make_public_project(tmp_path / "public"),
            state=successful_state(),
            static_validation="PASS",
            compiler_validation="PASS",
            validation_attestation_sha256="d" * 64,
            initial_review_decision="PASS",
            rereview_decision=None,
            correction_count=0,
        )
    assert not destination.exists()
    assert not list(tmp_path.glob(".rsi-assemble-*"))


def test_assembly_requires_successful_coherent_state_and_empty_destination(tmp_path: Path) -> None:
    output = make_output(tmp_path)
    destination = tmp_path / "repository"
    destination.mkdir()
    (destination / "owned.txt").write_text("do not overwrite")
    blocked = successful_state()
    blocked = TaskState(
        **{
            **blocked.__dict__,
            "result": FinalStatus.BLOCKED,
        }
    )
    with pytest.raises(GeneratedTreeError):
        assemble_repository(
            output,
            "safe-task",
            PROJECT_ROOT,
            destination,
            public_project_root=make_public_project(tmp_path / "public"),
            state=blocked,
            static_validation="PASS",
            compiler_validation="PASS",
            validation_attestation_sha256="d" * 64,
            initial_review_decision="PASS",
            rereview_decision=None,
            correction_count=0,
        )
    assert (destination / "owned.txt").read_text() == "do not overwrite"
