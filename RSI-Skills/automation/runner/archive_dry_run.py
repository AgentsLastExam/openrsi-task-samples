from __future__ import annotations

import argparse
import os
import shutil
import stat
from pathlib import Path


class ArchiveError(RuntimeError):
    """A dry-run tree could not be archived without weakening its boundary."""


def _directory(path: Path, label: str) -> os.stat_result:
    try:
        metadata = path.lstat()
    except FileNotFoundError:
        raise ArchiveError(f"{label} was missing") from None
    if path.is_symlink() or not stat.S_ISDIR(metadata.st_mode):
        raise ArchiveError(f"{label} was not a regular directory")
    return metadata


def _validate_component(path: Path) -> None:
    if path.name == "auth.json" or ".codex" in path.parts:
        raise ArchiveError("credential material cannot enter a dry-run archive")


def _copy_tree(source: Path, destination: Path) -> None:
    destination.mkdir(mode=0o700)
    with os.scandir(source) as entries:
        for entry in entries:
            source_path = Path(entry.path)
            destination_path = destination / entry.name
            _validate_component(source_path)
            metadata = entry.stat(follow_symlinks=False)
            if stat.S_ISLNK(metadata.st_mode):
                raise ArchiveError("dry-run source contained a symlink")
            if stat.S_ISDIR(metadata.st_mode):
                _copy_tree(source_path, destination_path)
                continue
            if not stat.S_ISREG(metadata.st_mode):
                raise ArchiveError("dry-run source contained a special file")
            flags = os.O_RDONLY
            if hasattr(os, "O_NOFOLLOW"):
                flags |= os.O_NOFOLLOW
            try:
                source_fd = os.open(source_path, flags)
            except OSError:
                raise ArchiveError("dry-run source changed during archival") from None
            try:
                opened = os.fstat(source_fd)
                if (
                    not stat.S_ISREG(opened.st_mode)
                    or opened.st_dev != metadata.st_dev
                    or opened.st_ino != metadata.st_ino
                ):
                    raise ArchiveError("dry-run source changed during archival")
                destination_fd = os.open(
                    destination_path,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                    0o600,
                )
                try:
                    with os.fdopen(source_fd, "rb", closefd=False) as input_stream:
                        with os.fdopen(
                            destination_fd, "wb", closefd=False
                        ) as output_stream:
                            shutil.copyfileobj(input_stream, output_stream)
                finally:
                    os.close(destination_fd)
            finally:
                os.close(source_fd)


def _normalize_tree(root: Path, owner_uid: int, owner_gid: int) -> None:
    for current, directories, files in os.walk(root, topdown=False):
        current_path = Path(current)
        for file_name in files:
            path = current_path / file_name
            path.chmod(0o600)
            os.chown(path, owner_uid, owner_gid)
        for directory_name in directories:
            path = current_path / directory_name
            path.chmod(0o700)
            os.chown(path, owner_uid, owner_gid)
    root.chmod(0o700)
    os.chown(root, owner_uid, owner_gid)


def archive_dry_run(
    source: Path,
    archive_root: Path,
    run_id: str,
    attempt: str,
    owner_uid: int,
    owner_gid: int,
) -> Path:
    if not run_id.isascii() or not run_id.isdigit():
        raise ArchiveError("run id was invalid")
    if not attempt.isascii() or not attempt.isdigit():
        raise ArchiveError("run attempt was invalid")
    if (
        type(owner_uid) is not int
        or type(owner_gid) is not int
        or owner_uid < 0
        or owner_gid < 0
    ):
        raise ArchiveError("archive owner was invalid")

    _directory(source, "dry-run source")
    _directory(archive_root, "archive root")
    _validate_component(source)

    leaf = f"{run_id}-{attempt}"
    destination = archive_root / leaf
    if destination.exists() or destination.is_symlink():
        raise ArchiveError("dry-run archive already exists")
    partial = archive_root / f".{leaf}.partial-{os.getpid()}"
    if partial.exists() or partial.is_symlink():
        raise ArchiveError("partial dry-run archive already exists")

    try:
        _copy_tree(source, partial)
        _normalize_tree(partial, owner_uid, owner_gid)
        if destination.exists() or destination.is_symlink():
            raise ArchiveError("dry-run archive already exists")
        partial.rename(destination)
    except Exception:
        shutil.rmtree(partial, ignore_errors=True)
        raise
    return destination


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Archive a successful self-hosted Discussion Task dry run."
    )
    parser.add_argument("--source", required=True, type=Path)
    parser.add_argument("--archive-root", required=True, type=Path)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--attempt", required=True)
    parser.add_argument("--owner-uid", required=True, type=int)
    parser.add_argument("--owner-gid", required=True, type=int)
    return parser


def main(argv: list[str] | None = None) -> int:
    arguments = _parser().parse_args(argv)
    try:
        result = archive_dry_run(
            arguments.source,
            arguments.archive_root,
            arguments.run_id,
            arguments.attempt,
            arguments.owner_uid,
            arguments.owner_gid,
        )
    except ArchiveError as error:
        raise SystemExit(str(error)) from None
    print(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
