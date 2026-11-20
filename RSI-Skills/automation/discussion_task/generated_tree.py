from __future__ import annotations

from .source import SOURCE

import hashlib
import json
import os
import re
import shutil
import stat
import tempfile
import tomllib
import unicodedata
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path

from .models import FinalStatus, Phase, TaskState

MAX_SLUG_BYTES = 63
MAX_REPOSITORY_NAME_BYTES = 100
MAX_COMPONENT_BYTES = 255
MAX_RELATIVE_PATH_BYTES = 4096
_REQUIRED_FILES = frozenset(
    {
        "task.toml",
        "instruction.md",
        "README.md",
        "environment/Dockerfile",
        "tests/test.sh",
        "solution/solve.sh",
    }
)
_SUCCESSFUL = frozenset(
    {FinalStatus.PASS, FinalStatus.REVIEWED_WITH_FINAL_CORRECTIONS}
)
_REVIEW_DECISIONS = frozenset({"PASS", "CHANGES_REQUIRED", "BLOCKED"})
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_PORTABLE_COMPONENT = re.compile(r"[A-Za-z0-9._-]+\Z")
_GIT_SHORT_ALIAS = re.compile(r"\.?git~[1-9][0-9]*\Z", re.IGNORECASE)
_PRIVATE_CONTROLLER_FILENAMES = frozenset({"assumptions-result-binding.json"})
_WINDOWS_DEVICES = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{number}" for number in range(1, 10)}
    | {f"LPT{number}" for number in range(1, 10)}
)
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_DIRECTORY = getattr(os, "O_DIRECTORY", 0)
_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
LOCAL_BUNDLED_SKILLS = ("harbor-task-validator", "rsi-task-runner")
LEGACY_CLUSTER_BUNDLED_SKILLS = (
    "multi-node-harbor-task-validator",
    "multi-node-rsi-task-runner",
)
CLUSTER_BUNDLED_SKILLS = (
    "cluster-harbor-task-validator",
    "cluster-rsi-task-runner",
)
BUNDLED_SKILLS = LOCAL_BUNDLED_SKILLS + CLUSTER_BUNDLED_SKILLS


class GeneratedTreeError(ValueError):
    """Generated output did not satisfy the safe publication boundary."""


@dataclass(frozen=True)
class AssemblyManifest:
    """Trusted hashes and deterministic bytes produced by repository assembly."""

    repository_root: Path
    slug: str
    task_tree_sha256: str
    validator_tree_sha256: str
    runner_tree_sha256: str
    harness_tree_sha256: str
    readme_bytes: bytes
    provenance_bytes: bytes
    schema: int = 1
    cluster_validator_tree_sha256: str | None = None
    cluster_runner_tree_sha256: str | None = None


@dataclass(frozen=True)
class AssemblyPreflight:
    """Mutation-free validation result for the exact assembly inputs."""

    repository_root: Path
    slug: str
    task_tree_sha256: str
    validator_tree_sha256: str
    runner_tree_sha256: str
    harness_tree_sha256: str
    readme_bytes: bytes
    provenance_bytes: bytes
    schema: int = 1
    cluster_validator_tree_sha256: str | None = None
    cluster_runner_tree_sha256: str | None = None


def manifest_skill_hashes(
    manifest: AssemblyManifest | AssemblyPreflight,
) -> dict[str, str]:
    """Return only the exact skill set authorized by a supported bundle schema."""
    if type(manifest.schema) is not int or manifest.schema not in {1, 2, 3}:
        raise GeneratedTreeError("trusted assembly manifest was invalid")
    hashes = {
        LOCAL_BUNDLED_SKILLS[0]: manifest.validator_tree_sha256,
        LOCAL_BUNDLED_SKILLS[1]: manifest.runner_tree_sha256,
    }
    cluster_hashes = (
        manifest.cluster_validator_tree_sha256,
        manifest.cluster_runner_tree_sha256,
    )
    if manifest.schema == 1:
        if any(value is not None for value in cluster_hashes):
            raise GeneratedTreeError("trusted assembly manifest was invalid")
    else:
        names = LEGACY_CLUSTER_BUNDLED_SKILLS if manifest.schema == 2 else CLUSTER_BUNDLED_SKILLS
        hashes.update(zip(names, cluster_hashes))
    if any(
        not isinstance(value, str) or _SHA256.fullmatch(value) is None
        for value in hashes.values()
    ):
        raise GeneratedTreeError("trusted assembly manifest was invalid")
    return hashes


@dataclass(frozen=True)
class _Entry:
    relative: str
    mode: int
    size: int
    device: int
    inode: int
    links: int
    modified_ns: int
    changed_ns: int
    is_directory: bool


def _slug(value: object) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError("slug must be a lowercase GitHub-safe name")
    try:
        encoded = value.encode("ascii")
    except UnicodeEncodeError:
        raise ValueError("slug must be a lowercase GitHub-safe name") from None
    parts = value.split("-")
    if (
        len(encoded) > MAX_SLUG_BYTES
        or any(not part or not part.isalnum() or part.lower() != part for part in parts)
    ):
        raise ValueError("slug must be a lowercase GitHub-safe name")
    return value


def repository_name(slug: str, discussion_number: int) -> str:
    safe_slug = _slug(slug)
    if type(discussion_number) is not int or discussion_number < 1:
        raise ValueError("discussion number must be a positive integer")
    name = f"{SOURCE.task_prefix}{safe_slug}-d{discussion_number}"
    if len(name.encode("ascii")) > MAX_REPOSITORY_NAME_BYTES:
        raise ValueError("repository name exceeds GitHub's length limit")
    return name


def _path_component(name: str) -> bytes:
    basename = name.split(".", 1)[0].upper()
    if (
        not name
        or name in {".", ".."}
        or name.casefold() == ".git"
        or _GIT_SHORT_ALIAS.fullmatch(name) is not None
        or basename in _WINDOWS_DEVICES
        or "/" in name
        or "\\" in name
        or name != name.strip()
        or name.endswith(".")
        or unicodedata.normalize("NFC", name) != name
        or any(unicodedata.category(character).startswith("C") for character in name)
    ):
        raise GeneratedTreeError("generated tree contains an unsafe path component")
    try:
        encoded = name.encode("ascii", errors="strict")
    except UnicodeEncodeError:
        raise GeneratedTreeError("generated tree contains an unsafe path component") from None
    if len(encoded) > MAX_COMPONENT_BYTES or _PORTABLE_COMPONENT.fullmatch(name) is None:
        raise GeneratedTreeError("generated tree contains an unsafe path component")
    return encoded


def _canonical_mode(value: int) -> int:
    return stat.S_IFMT(value) | stat.S_IMODE(value)


def _git_preserved_mode(value: int) -> int:
    """Return the canonical mode which a normal Git commit/clone preserves.

    Git records directories as trees and derives a regular file's executable
    class from its owner-execute bit. Other POSIX permission bits are
    deliberately not represented.
    """
    if stat.S_ISDIR(value):
        return 0o40000
    if stat.S_ISREG(value):
        return 0o100755 if stat.S_IMODE(value) & stat.S_IXUSR else 0o100644
    raise GeneratedTreeError("generated tree contains an unsupported Git mode")


def _metadata(metadata: os.stat_result, relative: str) -> _Entry:
    mode = _canonical_mode(metadata.st_mode)
    is_directory = stat.S_ISDIR(mode)
    if not is_directory and not stat.S_ISREG(mode):
        raise GeneratedTreeError(
            "generated tree may contain only regular files and directories"
        )
    if not is_directory and metadata.st_nlink != 1:
        raise GeneratedTreeError("generated tree may not contain hard links")
    if stat.S_IMODE(mode) & (stat.S_ISUID | stat.S_ISGID | stat.S_ISVTX):
        raise GeneratedTreeError("generated tree contains an unsafe file mode")
    return _Entry(
        relative=relative,
        mode=mode,
        size=0 if is_directory else metadata.st_size,
        device=metadata.st_dev,
        inode=metadata.st_ino,
        links=metadata.st_nlink,
        modified_ns=metadata.st_mtime_ns,
        changed_ns=metadata.st_ctime_ns,
        is_directory=is_directory,
    )


def _same_entry(metadata: os.stat_result, expected: _Entry) -> bool:
    return (
        _canonical_mode(metadata.st_mode) == expected.mode
        and metadata.st_dev == expected.device
        and metadata.st_ino == expected.inode
        and metadata.st_nlink == expected.links
        and metadata.st_mtime_ns == expected.modified_ns
        and metadata.st_ctime_ns == expected.changed_ns
        and (expected.is_directory or metadata.st_size == expected.size)
    )


def _root_metadata(metadata: os.stat_result) -> tuple[int, int, int, int, int, int]:
    return (
        _canonical_mode(metadata.st_mode),
        metadata.st_dev,
        metadata.st_ino,
        metadata.st_nlink,
        metadata.st_mtime_ns,
        metadata.st_ctime_ns,
    )


def _regular_metadata(
    metadata: os.stat_result,
) -> tuple[int, int, int, int, int, int, int]:
    return (*_root_metadata(metadata), metadata.st_size)


@contextmanager
def _open_root(path: Path) -> Iterator[int]:
    absolute = path.absolute()
    try:
        before = os.stat(absolute, follow_symlinks=False)
    except OSError:
        raise GeneratedTreeError("generated tree root must be a regular directory") from None
    if not stat.S_ISDIR(before.st_mode):
        raise GeneratedTreeError("generated tree root must be a regular directory")
    try:
        descriptor = os.open(
            absolute,
            os.O_RDONLY | _DIRECTORY | _NOFOLLOW | _CLOEXEC,
        )
    except OSError:
        raise GeneratedTreeError("generated tree root must be a regular directory") from None
    try:
        after = os.fstat(descriptor)
        if _root_metadata(before) != _root_metadata(after):
            raise GeneratedTreeError("generated tree changed while it was being inspected")
        yield descriptor
        final = os.fstat(descriptor)
        if _root_metadata(after) != _root_metadata(final):
            raise GeneratedTreeError("generated tree changed while it was being inspected")
    finally:
        os.close(descriptor)


def _scan_directory(
    descriptor: int,
    prefix: str,
    result: list[_Entry],
) -> None:
    try:
        entries = list(os.scandir(descriptor))
    except OSError:
        raise GeneratedTreeError("generated tree could not be inspected safely") from None
    named: list[tuple[bytes, os.DirEntry[str]]] = []
    casefolded: set[str] = set()
    for item in entries:
        encoded = _path_component(item.name)
        collision_key = item.name.casefold()
        if collision_key in casefolded:
            raise GeneratedTreeError(
                "generated tree contains a case-insensitive path collision"
            )
        casefolded.add(collision_key)
        named.append((encoded, item))
    named.sort(key=lambda item: item[0])

    for _, item in named:
        relative = item.name if not prefix else f"{prefix}/{item.name}"
        if len(relative.encode("utf-8")) > MAX_RELATIVE_PATH_BYTES:
            raise GeneratedTreeError("generated tree contains an overlong path")
        try:
            before = item.stat(follow_symlinks=False)
        except OSError:
            raise GeneratedTreeError("generated tree changed while it was being inspected") from None
        entry = _metadata(before, relative)
        result.append(entry)
        if entry.is_directory:
            try:
                child = os.open(
                    item.name,
                    os.O_RDONLY | _DIRECTORY | _NOFOLLOW | _CLOEXEC,
                    dir_fd=descriptor,
                )
            except OSError:
                raise GeneratedTreeError(
                    "generated tree may contain only regular files and directories"
                ) from None
            try:
                if not _same_entry(os.fstat(child), entry):
                    raise GeneratedTreeError(
                        "generated tree changed while it was being inspected"
                    )
                _scan_directory(child, relative, result)
                if not _same_entry(os.fstat(child), entry):
                    raise GeneratedTreeError(
                        "generated tree changed while it was being inspected"
                    )
            finally:
                os.close(child)


def _scan(descriptor: int) -> tuple[_Entry, ...]:
    result: list[_Entry] = []
    _scan_directory(descriptor, "", result)
    result.sort(key=lambda item: item.relative.encode("utf-8"))
    return tuple(result)


def _reject_empty_directories(entries: tuple[_Entry, ...]) -> None:
    parents = {
        item.relative.rpartition("/")[0]
        for item in entries
        if "/" in item.relative
    }
    if any(item.is_directory and item.relative not in parents for item in entries):
        raise GeneratedTreeError(
            "generated tree contains an empty Git-unpreserved directory"
        )


def _git_preserved_entries(entries: tuple[_Entry, ...]) -> tuple[_Entry, ...]:
    """Return the file tree a normal Git commit can actually preserve."""
    preserved_directories: set[str] = set()
    for item in entries:
        if item.is_directory:
            continue
        parent = item.relative.rpartition("/")[0]
        while parent:
            preserved_directories.add(parent)
            parent = parent.rpartition("/")[0]
    return tuple(
        item
        for item in entries
        if not item.is_directory or item.relative in preserved_directories
    )


def _reject_private_controller_paths(entries: tuple[_Entry, ...]) -> None:
    if any(
        not item.is_directory
        and item.relative.rpartition("/")[2] in _PRIVATE_CONTROLLER_FILENAMES
        for item in entries
    ):
        raise GeneratedTreeError("generated task contains private controller material")


def _task_entries(entries: tuple[_Entry, ...], slug: str) -> tuple[_Entry, ...]:
    top = tuple(item for item in entries if "/" not in item.relative)
    if (
        len(top) != 1
        or top[0].relative != slug
        or not top[0].is_directory
        or any(
            item.relative != slug and not item.relative.startswith(slug + "/")
            for item in entries
        )
    ):
        raise GeneratedTreeError("output must contain exactly one task directory")
    nested = tuple(
        _Entry(
            relative=item.relative[len(slug) + 1 :],
            mode=item.mode,
            size=item.size,
            device=item.device,
            inode=item.inode,
            links=item.links,
            modified_ns=item.modified_ns,
            changed_ns=item.changed_ns,
            is_directory=item.is_directory,
        )
        for item in entries
        if item.relative.startswith(slug + "/")
    )
    available = {item.relative for item in nested if not item.is_directory}
    if not _REQUIRED_FILES.issubset(available):
        raise GeneratedTreeError("generated tree is missing a required task file")
    nested = _git_preserved_entries(nested)
    _reject_private_controller_paths(nested)
    return nested


def _publication_harness_entries(entries: tuple[_Entry, ...]) -> tuple[_Entry, ...]:
    filtered = tuple(
        entry
        for entry in entries
        if not (
            entry.relative == ".venv"
            or entry.relative.startswith(".venv/")
            or (
                entry.relative.startswith("logs/runs/")
                and entry.relative != "logs/runs/.gitkeep"
            )
        )
    )
    files = {entry.relative for entry in filtered if not entry.is_directory}
    directories = {entry.relative for entry in filtered if entry.is_directory}
    if not {
        "pyproject.toml",
        "uv.lock",
        "logs/runs/.gitkeep",
    }.issubset(files) or "src/rsi_harness" not in directories:
        raise GeneratedTreeError("public Harness checkout is incomplete")
    _reject_empty_directories(filtered)
    return filtered


def validate_generated_tree_hash(
    output_root: str | Path,
    slug: str,
) -> tuple[Path, str]:
    try:
        safe_slug = _slug(slug)
    except ValueError as error:
        raise GeneratedTreeError(str(error)) from None
    output = Path(output_root)
    with _open_root(output) as descriptor:
        entries = _task_entries(_scan(descriptor), safe_slug)
        digest = _hash_entries(
            descriptor,
            entries,
            prefix=(safe_slug,),
        )
    return output / safe_slug, digest


def validate_generated_tree(
    output_root: str | Path,
    slug: str,
) -> Path:
    task, _ = validate_generated_tree_hash(
        output_root,
        slug,
    )
    return task


def _open_directory_path(root: int, parts: tuple[str, ...]) -> int:
    descriptor = os.dup(root)
    try:
        for part in parts:
            child = os.open(
                part,
                os.O_RDONLY | _DIRECTORY | _NOFOLLOW | _CLOEXEC,
                dir_fd=descriptor,
            )
            os.close(descriptor)
            descriptor = child
        return descriptor
    except OSError:
        os.close(descriptor)
        raise GeneratedTreeError("generated tree changed while it was being inspected") from None


@contextmanager
def _open_regular(root: int, entry: _Entry, *, prefix: tuple[str, ...] = ()) -> Iterator[int]:
    parts = prefix + tuple(entry.relative.split("/"))
    parent = _open_directory_path(root, parts[:-1])
    try:
        try:
            descriptor = os.open(
                parts[-1], os.O_RDONLY | _NOFOLLOW | _CLOEXEC, dir_fd=parent
            )
        except OSError:
            raise GeneratedTreeError(
                "generated tree changed while it was being inspected"
            ) from None
    finally:
        os.close(parent)
    try:
        if not _same_entry(os.fstat(descriptor), entry):
            raise GeneratedTreeError("generated tree changed while it was being inspected")
        yield descriptor
        if not _same_entry(os.fstat(descriptor), entry):
            raise GeneratedTreeError("generated tree changed while it was being inspected")
    finally:
        os.close(descriptor)


def _hash_entries(
    root: int,
    entries: tuple[_Entry, ...],
    *,
    prefix: tuple[str, ...] = (),
) -> str:
    digest = hashlib.sha256()
    for entry in entries:
        digest.update(format(_git_preserved_mode(entry.mode), "o").encode("ascii"))
        digest.update(b"\0")
        digest.update(entry.relative.encode("utf-8"))
        digest.update(b"\0")
        digest.update(str(entry.size).encode("ascii"))
        digest.update(b"\0")
        if entry.is_directory:
            continue
        read = 0
        with _open_regular(root, entry, prefix=prefix) as descriptor:
            while True:
                chunk = os.read(descriptor, 1024 * 1024)
                if not chunk:
                    break
                read += len(chunk)
                digest.update(chunk)
        if read != entry.size:
            raise GeneratedTreeError("generated tree changed while it was being inspected")
    return digest.hexdigest()


def task_tree_hash(task_root: str | Path) -> str:
    """Hash a publishable tree using only modes preserved by normal Git.

    Directory entries use ``40000``; regular files use ``100644`` or
    ``100755`` according to whether owner-execute is set. The remaining POSIX
    permission bits are intentionally outside the publication hash.
    """
    with _open_root(Path(task_root)) as descriptor:
        entries = _scan(descriptor)
        _reject_empty_directories(entries)
        _reject_private_controller_paths(entries)
        return _hash_entries(
            descriptor,
            entries,
        )


def _validate_state(state: TaskState) -> None:
    if type(state) is not TaskState:
        raise GeneratedTreeError("publication requires a valid Task State")
    try:
        TaskState.from_dict(state.to_dict())
    except (TypeError, ValueError):
        raise GeneratedTreeError("publication requires a valid Task State") from None
    if (
        state.phase not in {Phase.PUBLISHING, Phase.PUBLISHED}
        or state.result not in _SUCCESSFUL
        or state.confirmation.sha256 is None
        or state.confirmation.confirmed_by_comment_id is None
    ):
        raise GeneratedTreeError("only a confirmed successful task may be assembled")


def _provenance(
    state: TaskState,
    tree_hash: str,
    *,
    static_validation: str,
    compiler_validation: str,
    validation_attestation_sha256: str,
    initial_review_decision: str,
    rereview_decision: str | None,
    correction_count: int,
) -> dict[str, object]:
    if static_validation != "PASS" or compiler_validation != "PASS":
        raise GeneratedTreeError("static and compiler validation must pass before publication")
    if (
        not isinstance(validation_attestation_sha256, str)
        or _SHA256.fullmatch(validation_attestation_sha256) is None
    ):
        raise GeneratedTreeError("validation attestation binding is invalid")
    if initial_review_decision not in _REVIEW_DECISIONS or (
        rereview_decision is not None and rereview_decision not in _REVIEW_DECISIONS
    ):
        raise GeneratedTreeError("review provenance is invalid")
    if type(correction_count) is not int or correction_count not in {0, 1, 2}:
        raise GeneratedTreeError("correction count is invalid")
    if state.result is FinalStatus.PASS:
        coherent = (
            initial_review_decision == "PASS"
            and rereview_decision is None
            and correction_count == 0
        ) or (
            initial_review_decision == "CHANGES_REQUIRED"
            and rereview_decision == "PASS"
            and correction_count == 1
        )
    else:
        coherent = (
            initial_review_decision == "CHANGES_REQUIRED"
            and rereview_decision == "CHANGES_REQUIRED"
            and correction_count == 2
        )
    if not coherent:
        raise GeneratedTreeError("review provenance is inconsistent with final status")
    assert state.result is not None
    assert state.confirmation.sha256 is not None
    return {
        "schema": 1,
        "source": {
            "discussion_url": state.source.discussion_url,
            "discussion_node_id": state.source.discussion_node_id,
            "discussion_number": state.source.discussion_number,
        },
        "proposal_sha256": state.proposal.sha256,
        "confirmation_sha256": state.confirmation.sha256,
        "skills_commit": state.skills.commit,
        "public_commit": state.public.commit,
        "task_tree_sha256": tree_hash,
        "final_status": state.result.value,
        "static_validation": static_validation,
        "compiler_validation": compiler_validation,
        "validation_attestation_sha256": validation_attestation_sha256,
        "initial_review_decision": initial_review_decision,
        "rereview_decision": rereview_decision,
        "correction_count": correction_count,
    }


def _copy_file(
    source_root: int,
    source_entry: _Entry,
    destination: Path,
    *,
    prefix: tuple[str, ...] = (),
) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW | _CLOEXEC
    try:
        target = os.open(destination, flags, stat.S_IMODE(source_entry.mode))
    except OSError:
        raise GeneratedTreeError("repository assembly could not create a regular file") from None
    try:
        written = 0
        with _open_regular(source_root, source_entry, prefix=prefix) as source:
            while True:
                chunk = os.read(source, 1024 * 1024)
                if not chunk:
                    break
                view = memoryview(chunk)
                while view:
                    count = os.write(target, view)
                    if count <= 0:
                        raise OSError("short write")
                    written += count
                    view = view[count:]
        if written != source_entry.size:
            raise GeneratedTreeError("generated tree changed while it was being copied")
        os.fchmod(target, stat.S_IMODE(source_entry.mode))
        os.fsync(target)
    except GeneratedTreeError:
        raise
    except OSError:
        raise GeneratedTreeError("repository assembly could not copy a regular file") from None
    finally:
        os.close(target)


def _copy_tree(
    source_root: int,
    entries: tuple[_Entry, ...],
    destination: Path,
    *,
    root_mode: int,
    prefix: tuple[str, ...] = (),
) -> None:
    destination.mkdir(mode=0o700)
    directories: list[tuple[Path, int]] = []
    for entry in entries:
        target = destination.joinpath(*entry.relative.split("/"))
        if entry.is_directory:
            target.mkdir(mode=0o700)
            directories.append((target, stat.S_IMODE(entry.mode)))
        else:
            _copy_file(source_root, entry, target, prefix=prefix)
    for target, mode in reversed(directories):
        target.chmod(mode, follow_symlinks=False)
    destination.chmod(stat.S_IMODE(root_mode), follow_symlinks=False)


def _write_new(path: Path, body: bytes, mode: int = 0o644) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW | _CLOEXEC
    try:
        descriptor = os.open(path, flags, mode)
        try:
            view = memoryview(body)
            while view:
                count = os.write(descriptor, view)
                if count <= 0:
                    raise OSError("short write")
                view = view[count:]
            os.fchmod(descriptor, mode)
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    except OSError:
        raise GeneratedTreeError("repository assembly could not write support files") from None


def _requests_sandbox(root: int, entries: tuple[_Entry, ...], slug: str) -> bool:
    entry = next(item for item in entries if item.relative == "task.toml")
    chunks = []
    with _open_regular(root, entry, prefix=(slug,)) as descriptor:
        while chunk := os.read(descriptor, 1024 * 1024):
            chunks.append(chunk)
    try:
        config = tomllib.loads(b"".join(chunks).decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError):
        raise GeneratedTreeError("generated task.toml is not valid TOML") from None
    metadata = config.get("metadata")
    rsi_harness = metadata.get("rsi_harness") if isinstance(metadata, dict) else None
    return isinstance(rsi_harness, dict) and "sandbox" in rsi_harness


def _readme(
    slug: str,
    discussion_url: str,
    *,
    sandbox: bool,
    schema: int = 3,
) -> bytes:
    sandbox_note = (
        "The task requests managed sandboxes, so validation and runs need "
        "`--sandbox-policy` with an operator-reviewed policy, proposed in "
        f"`./{slug}/operator-policy.toml`. On cluster runs supported by the bundled "
        "Harness and task topology, the sandboxes run "
        "on a remote backend (`[environments.host] backend = \"e2b\"`, "
        '`"modal"` or `"daytona"` in that policy).\n\n'
        if sandbox
        else ""
    )
    if schema in {2, 3}:
        names = LEGACY_CLUSTER_BUNDLED_SKILLS if schema == 2 else CLUSTER_BUNDLED_SKILLS
        cluster_note = (
            "pair, including a single-node allocation. The `multi-node-` names also "
            "cover single-node cluster tasks.\n\n"
            if schema == 2 else "pair, including a single-node allocation.\n\n"
        )
        return (
            f"# {slug}\n\n"
            "This private repository is a self-contained workspace generated from an "
            "accepted RSI Index proposal. It includes the Harbor task, the bundled "
            "read-only `RSI-Harness`, and four repository-local skills for validation "
            "and execution.\n\n"
            f"Source Discussion: {discussion_url}\n\n"
            "## Repository structure\n\n"
            f"- `./{slug}/` — the generated Harbor task.\n"
            "- `./RSI-Harness/` — the bundled read-only runtime.\n"
            "- `./.agents/skills/` — the local Docker and cluster validator/runner pairs.\n\n"
            "The `$...` lines below are skill invocations for your coding agent, not "
            "shell commands. You must have access to the compute resources declared "
            f"in `./{slug}/task.toml` (GPUs only when required).\n\n"
            f"{sandbox_note}"
            "Choose the pair for the execution backend. Linux Docker (including over SSH) "
            "uses the local pair. Native macOS Docker Desktop also uses that pair "
            "only when the bundled Harness supports it and the CPU-only, non-sandbox, "
            "split-WORKDIR task and credential route pass validation; follow its "
            "macOS guide without sudo. Cluster backends (LSF, Slurm, Kubernetes, "
            "PBS Pro or PJM), when supported by the bundled Harness, use the cluster "
            f"{cluster_note}"
            "## 1. Validate the task\n\n"
            "Perform real environment validation with the validator for your backend.\n\n"
            "Local Docker:\n\n"
            f"```text\n$harbor-task-validator ./{slug}\n```\n\n"
            "Cluster:\n\n"
            f"```text\n${names[0]} ./{slug}\n```\n\n"
            "## 2. Run the task\n\n"
            "After validation passes, use the matching runner with the bundled "
            "read-only `RSI-Harness`.\n\n"
            "Local Docker:\n\n```text\n$rsi-task-runner\n```\n\n"
            f"Cluster:\n\n```text\n${names[1]}\n```\n\n"
            "## 3. Submit the trajectory\n\n"
            "After the run finishes, commit the completed experiment trajectory "
            "generated by the selected runner and push it to this private repository. "
            "The task submission is complete only after that push succeeds.\n\n"
        ).encode()
    return (
        f"# {slug}\n\n"
        "This private repository is a self-contained workspace generated from an "
        "accepted RSI Index proposal. It includes the Harbor task, the bundled "
        "read-only `RSI-Harness`, and two repository-local skills for validation "
        "and execution.\n\n"
        f"Source Discussion: {discussion_url}\n\n"
        "## Repository structure\n\n"
        f"- `./{slug}/` — the generated Harbor task.\n"
        "- `./RSI-Harness/` — the bundled read-only runtime used to validate and "
        "run the task.\n"
        "- `./.agents/skills/` — the bundled `harbor-task-validator` and "
        "`rsi-task-runner` skills.\n\n"
        "The `$...` lines below are skill invocations for your coding agent, not "
        "shell commands. To complete this contribution, you must have access to "
        f"the compute resources declared in `./{slug}/task.toml` "
        "(GPUs only when required).\n\n"
        f"{sandbox_note}"
        "## 1. Validate the task\n\n"
        "Invoke `harbor-task-validator` first to perform real environment "
        "validation for the complete task.\n\n"
        f"```text\n$harbor-task-validator ./{slug}\n```\n\n"
        "## 2. Run the task\n\n"
        "After validation passes, invoke `rsi-task-runner` to run, monitor, and "
        "recover the task with the bundled read-only `RSI-Harness`.\n\n"
        "```text\n$rsi-task-runner\n```\n\n"
        "## 3. Submit the trajectory\n\n"
        "After the run finishes, commit the completed experiment trajectory "
        "generated by `rsi-task-runner` and push it to this private repository. "
        "The task submission is complete only after that push succeeds.\n\n"
    ).encode()


def _open_skill_bundle(
    project: int,
    descriptors: ExitStack,
) -> dict[str, tuple[int, tuple[_Entry, ...], int, str]]:
    skills = {}
    labels = ("validator", "runner", "cluster validator", "cluster runner")
    for name, label in zip(BUNDLED_SKILLS, labels):
        descriptor = _open_directory_path(project, (".agents", "skills", name))
        descriptors.callback(os.close, descriptor)
        entries = _scan(descriptor)
        _reject_empty_directories(entries)
        if not any(
            item.relative == "SKILL.md" and not item.is_directory for item in entries
        ):
            raise GeneratedTreeError(f"{label} skill is incomplete")
        skills[name] = (
            descriptor,
            entries,
            _canonical_mode(os.fstat(descriptor).st_mode),
            _hash_entries(descriptor, entries),
        )
    return skills


def _bundle_provenance_bytes(
    provenance: dict[str, object],
    skill_hashes: dict[str, str],
    harness_hash: str,
) -> bytes:
    provenance = dict(
        provenance,
        schema=3,
        bundle_hashes={**skill_hashes, "RSI-Harness": harness_hash},
    )
    return (
        json.dumps(provenance, sort_keys=True, indent=2, ensure_ascii=False).encode(
            "utf-8"
        )
        + b"\n"
    )


def preflight_repository_assembly(
    output_root: str | Path,
    slug: str,
    private_project_root: str | Path,
    destination: str | Path,
    *,
    public_project_root: str | Path,
    state: TaskState,
    static_validation: str,
    compiler_validation: str,
    validation_attestation_sha256: str,
    initial_review_decision: str,
    rereview_decision: str | None,
    correction_count: int,
) -> AssemblyPreflight:
    """Validate every assembly input without creating or replacing a path."""
    try:
        safe_slug = _slug(slug)
    except ValueError as error:
        raise GeneratedTreeError(str(error)) from None
    _validate_state(state)
    output = Path(output_root)
    project = Path(private_project_root)
    public_project = Path(public_project_root)
    target = Path(destination).absolute()
    if target.exists() or target.is_symlink():
        raise GeneratedTreeError("repository assembly destination must not already exist")
    try:
        parent_metadata = os.stat(target.parent, follow_symlinks=False)
    except OSError:
        raise GeneratedTreeError(
            "repository assembly parent must be a regular directory"
        ) from None
    if not stat.S_ISDIR(parent_metadata.st_mode):
        raise GeneratedTreeError("repository assembly parent must be a regular directory")

    with _open_root(output) as output_descriptor:
        output_entries = _scan(output_descriptor)
        task_entries = _task_entries(output_entries, safe_slug)
        tree_hash = _hash_entries(output_descriptor, task_entries, prefix=(safe_slug,))
        sandbox = _requests_sandbox(output_descriptor, task_entries, safe_slug)
        provenance = _provenance(
            state,
            tree_hash,
            static_validation=static_validation,
            compiler_validation=compiler_validation,
            validation_attestation_sha256=validation_attestation_sha256,
            initial_review_decision=initial_review_decision,
            rereview_decision=rereview_decision,
            correction_count=correction_count,
        )
        with _open_root(project) as project_descriptor, ExitStack() as descriptors:
            skills = _open_skill_bundle(project_descriptor, descriptors)
            skill_hashes = {name: item[3] for name, item in skills.items()}
        with _open_root(
            public_project
        ) as public_descriptor, ExitStack() as descriptors:
            harness_descriptor = _open_directory_path(
                public_descriptor, ("RSI-Harness",)
            )
            descriptors.callback(os.close, harness_descriptor)
            harness_entries = _publication_harness_entries(_scan(harness_descriptor))
            harness_tree_hash = _hash_entries(harness_descriptor, harness_entries)
    return AssemblyPreflight(
        repository_root=target,
        slug=safe_slug,
        task_tree_sha256=tree_hash,
        validator_tree_sha256=skill_hashes[LOCAL_BUNDLED_SKILLS[0]],
        runner_tree_sha256=skill_hashes[LOCAL_BUNDLED_SKILLS[1]],
        harness_tree_sha256=harness_tree_hash,
        readme_bytes=_readme(safe_slug, state.source.discussion_url, sandbox=sandbox),
        provenance_bytes=_bundle_provenance_bytes(
            provenance, skill_hashes, harness_tree_hash
        ),
        schema=3,
        cluster_validator_tree_sha256=skill_hashes[CLUSTER_BUNDLED_SKILLS[0]],
        cluster_runner_tree_sha256=skill_hashes[CLUSTER_BUNDLED_SKILLS[1]],
    )


def assemble_repository(
    output_root: str | Path,
    slug: str,
    private_project_root: str | Path,
    destination: str | Path,
    *,
    public_project_root: str | Path,
    state: TaskState,
    static_validation: str,
    compiler_validation: str,
    validation_attestation_sha256: str,
    initial_review_decision: str,
    rereview_decision: str | None,
    correction_count: int,
) -> AssemblyManifest:
    preflight = preflight_repository_assembly(
        output_root,
        slug,
        private_project_root,
        destination,
        public_project_root=public_project_root,
        state=state,
        static_validation=static_validation,
        compiler_validation=compiler_validation,
        validation_attestation_sha256=validation_attestation_sha256,
        initial_review_decision=initial_review_decision,
        rereview_decision=rereview_decision,
        correction_count=correction_count,
    )
    safe_slug = preflight.slug
    output = Path(output_root)
    project = Path(private_project_root)
    public_project = Path(public_project_root)
    target = Path(destination).absolute()
    if target.exists() or target.is_symlink():
        raise GeneratedTreeError("repository assembly destination must not already exist")
    parent = target.parent
    try:
        parent_metadata = os.stat(parent, follow_symlinks=False)
    except OSError:
        raise GeneratedTreeError("repository assembly parent must be a regular directory") from None
    if not stat.S_ISDIR(parent_metadata.st_mode):
        raise GeneratedTreeError("repository assembly parent must be a regular directory")

    temporary: Path | None = None
    with _open_root(output) as output_descriptor:
        output_entries = _scan(output_descriptor)
        task_entries = _task_entries(output_entries, safe_slug)
        task_root_entry = next(item for item in output_entries if item.relative == safe_slug)
        tree_hash = _hash_entries(output_descriptor, task_entries, prefix=(safe_slug,))
        provenance = _provenance(
            state,
            tree_hash,
            static_validation=static_validation,
            compiler_validation=compiler_validation,
            validation_attestation_sha256=validation_attestation_sha256,
            initial_review_decision=initial_review_decision,
            rereview_decision=rereview_decision,
            correction_count=correction_count,
        )
        with _open_root(project) as project_descriptor, _open_root(
            public_project
        ) as public_descriptor, ExitStack() as descriptors:
            skills = _open_skill_bundle(project_descriptor, descriptors)
            skill_hashes = {name: item[3] for name, item in skills.items()}
            harness_descriptor = _open_directory_path(
                public_descriptor, ("RSI-Harness",)
            )
            descriptors.callback(os.close, harness_descriptor)
            harness_root_mode = _canonical_mode(os.fstat(harness_descriptor).st_mode)
            harness_entries = _publication_harness_entries(_scan(harness_descriptor))
            harness_tree_hash = _hash_entries(harness_descriptor, harness_entries)
            provenance_bytes = _bundle_provenance_bytes(
                provenance, skill_hashes, harness_tree_hash
            )
            readme_bytes = _readme(
                safe_slug,
                state.source.discussion_url,
                sandbox=_requests_sandbox(output_descriptor, task_entries, safe_slug),
            )
            if (
                tree_hash != preflight.task_tree_sha256
                or skill_hashes != manifest_skill_hashes(preflight)
                or harness_tree_hash != preflight.harness_tree_sha256
                or provenance_bytes != preflight.provenance_bytes
                or readme_bytes != preflight.readme_bytes
            ):
                raise GeneratedTreeError("assembly inputs changed after preflight")
            try:
                temporary = Path(tempfile.mkdtemp(prefix=".rsi-assemble-", dir=parent))
            except OSError:
                raise GeneratedTreeError(
                    "repository assembly staging could not be created"
                ) from None
            try:
                _copy_tree(
                    output_descriptor,
                    task_entries,
                    temporary / safe_slug,
                    root_mode=task_root_entry.mode,
                    prefix=(safe_slug,),
                )
                destination_skills = temporary / ".agents/skills"
                destination_skills.mkdir(parents=True, mode=0o755)
                for name, (descriptor, entries, mode, _) in skills.items():
                    _copy_tree(
                        descriptor, entries, destination_skills / name, root_mode=mode
                    )
                _copy_tree(
                    harness_descriptor,
                    harness_entries,
                    temporary / "RSI-Harness",
                    root_mode=harness_root_mode,
                )
                claude = temporary / ".claude"
                claude.mkdir(mode=0o755)
                os.symlink("../.agents/skills", claude / "skills")
                rsi = temporary / ".rsi"
                rsi.mkdir(mode=0o755)
                _write_new(rsi / "provenance.json", provenance_bytes)
                _write_new(temporary / "README.md", readme_bytes)
                temporary.chmod(0o755)
                if _scan(output_descriptor) != output_entries:
                    raise GeneratedTreeError(
                        "generated tree changed while it was being copied"
                    )
                for name, (descriptor, entries, _, _) in skills.items():
                    if _scan(descriptor) != entries:
                        raise GeneratedTreeError(
                            "bundled skill changed while it was being copied"
                        )
                if (
                    _publication_harness_entries(_scan(harness_descriptor))
                    != harness_entries
                ):
                    raise GeneratedTreeError(
                        "public Harness changed while it was being copied"
                    )
                try:
                    os.replace(temporary, target)
                except OSError:
                    raise GeneratedTreeError(
                        "repository assembly destination could not be created"
                    ) from None
                temporary = None
            except GeneratedTreeError:
                raise
            except OSError:
                raise GeneratedTreeError(
                    "repository assembly support files could not be created"
                ) from None
            finally:
                if temporary is not None:
                    shutil.rmtree(temporary, ignore_errors=True)
    return AssemblyManifest(
        repository_root=target,
        slug=safe_slug,
        task_tree_sha256=tree_hash,
        validator_tree_sha256=skill_hashes[LOCAL_BUNDLED_SKILLS[0]],
        runner_tree_sha256=skill_hashes[LOCAL_BUNDLED_SKILLS[1]],
        harness_tree_sha256=harness_tree_hash,
        readme_bytes=readme_bytes,
        provenance_bytes=provenance_bytes,
        schema=3,
        cluster_validator_tree_sha256=skill_hashes[CLUSTER_BUNDLED_SKILLS[0]],
        cluster_runner_tree_sha256=skill_hashes[CLUSTER_BUNDLED_SKILLS[1]],
    )
