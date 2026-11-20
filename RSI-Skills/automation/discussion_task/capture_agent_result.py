from __future__ import annotations

import argparse
import os
import stat
import sys
from pathlib import Path
from typing import NoReturn

from .agent_results import MAX_RESULT_BYTES

MAX_FILE_BYTES = MAX_RESULT_BYTES
_RESULT_NAME = "result.json"
_READ_CHUNK_BYTES = 64 * 1024


class CaptureRejected(RuntimeError):
    """An Agent-controlled capture failed its trusted filesystem contract."""


class _ArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        del message
        raise CaptureRejected


def _absolute_path(value: Path) -> Path:
    path = Path(value)
    if not path.is_absolute() or ".." in path.parts or not path.name:
        raise CaptureRejected
    return path


def _directory_flags() -> int:
    return os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


def _source_signature(metadata: os.stat_result) -> tuple[int, ...]:
    return (
        metadata.st_dev,
        metadata.st_ino,
        metadata.st_mode,
        metadata.st_nlink,
        metadata.st_uid,
        metadata.st_gid,
        metadata.st_size,
        metadata.st_mtime_ns,
        metadata.st_ctime_ns,
    )


def _write_all(descriptor: int, body: bytes) -> None:
    offset = 0
    while offset < len(body):
        written = os.write(descriptor, body[offset:])
        if written < 1:
            raise CaptureRejected
        offset += written


def capture_agent_result(
    *,
    slot_directory: Path,
    destination: Path,
    expected_agent_uid: int,
    runner_uid: int,
    runner_gid: int,
) -> None:
    """Freeze exactly one bounded Agent result into a trusted controller dir."""

    slot = _absolute_path(slot_directory)
    target = _absolute_path(destination)
    if min(expected_agent_uid, runner_uid, runner_gid) < 0:
        raise CaptureRejected

    slot_descriptor = -1
    source_descriptor = -1
    parent_descriptor = -1
    target_descriptor = -1
    target_created = False
    capture_succeeded = False
    try:
        slot_descriptor = os.open(slot, _directory_flags())
        slot_before = os.fstat(slot_descriptor)
        if (
            not stat.S_ISDIR(slot_before.st_mode)
            or slot_before.st_uid != expected_agent_uid
            or stat.S_IMODE(slot_before.st_mode) != 0o700
        ):
            raise CaptureRejected

        # No process for expected_agent_uid may exist at this call site. Taking
        # directory ownership first closes pathname mutation before inspection.
        os.fchown(slot_descriptor, os.geteuid(), os.getegid())
        os.fchmod(slot_descriptor, 0o700)
        slot_after = os.fstat(slot_descriptor)
        if (
            not stat.S_ISDIR(slot_after.st_mode)
            or slot_after.st_dev != slot_before.st_dev
            or slot_after.st_ino != slot_before.st_ino
            or slot_after.st_uid != os.geteuid()
            or stat.S_IMODE(slot_after.st_mode) != 0o700
        ):
            raise CaptureRejected
        if os.listdir(slot_descriptor) != [_RESULT_NAME]:
            raise CaptureRejected

        source_descriptor = os.open(
            _RESULT_NAME,
            os.O_RDONLY
            | os.O_NOFOLLOW
            | os.O_NONBLOCK
            | os.O_CLOEXEC,
            dir_fd=slot_descriptor,
        )
        source_before = os.fstat(source_descriptor)
        if (
            not stat.S_ISREG(source_before.st_mode)
            or source_before.st_nlink != 1
            or source_before.st_uid != expected_agent_uid
            or stat.S_IMODE(source_before.st_mode) & 0o022
            or source_before.st_size < 1
            or source_before.st_size > MAX_FILE_BYTES
        ):
            raise CaptureRejected
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(
                source_descriptor,
                min(_READ_CHUNK_BYTES, MAX_FILE_BYTES + 1 - total),
            )
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
            if total > MAX_FILE_BYTES:
                raise CaptureRejected
        body = b"".join(chunks)
        source_after = os.fstat(source_descriptor)
        if (
            _source_signature(source_after) != _source_signature(source_before)
            or len(body) != source_before.st_size
        ):
            raise CaptureRejected

        parent_descriptor = os.open(target.parent, _directory_flags())
        parent = os.fstat(parent_descriptor)
        if (
            not stat.S_ISDIR(parent.st_mode)
            or parent.st_uid != runner_uid
            or stat.S_IMODE(parent.st_mode) != 0o700
        ):
            raise CaptureRejected
        target_descriptor = os.open(
            target.name,
            os.O_WRONLY
            | os.O_CREAT
            | os.O_EXCL
            | os.O_NOFOLLOW
            | os.O_CLOEXEC,
            0o600,
            dir_fd=parent_descriptor,
        )
        target_created = True
        _write_all(target_descriptor, body)
        os.fchown(target_descriptor, runner_uid, runner_gid)
        os.fchmod(target_descriptor, 0o600)
        os.fsync(target_descriptor)
        installed = os.fstat(target_descriptor)
        if (
            not stat.S_ISREG(installed.st_mode)
            or installed.st_nlink != 1
            or installed.st_uid != runner_uid
            or installed.st_gid != runner_gid
            or stat.S_IMODE(installed.st_mode) != 0o600
            or installed.st_size != len(body)
        ):
            raise CaptureRejected
        os.fsync(parent_descriptor)
        capture_succeeded = True
    except CaptureRejected:
        raise
    except (OSError, OverflowError, TypeError, ValueError):
        raise CaptureRejected from None
    finally:
        if target_descriptor >= 0:
            os.close(target_descriptor)
        if target_created and not capture_succeeded and parent_descriptor >= 0:
            # Preserve a pre-existing target (which O_EXCL never opened), but
            # remove a partial target created by this invocation on failure.
            try:
                os.unlink(target.name, dir_fd=parent_descriptor)
                os.fsync(parent_descriptor)
            except OSError:
                pass
        if parent_descriptor >= 0:
            os.close(parent_descriptor)
        if source_descriptor >= 0:
            os.close(source_descriptor)
        if slot_descriptor >= 0:
            os.close(slot_descriptor)


def build_parser() -> argparse.ArgumentParser:
    parser = _ArgumentParser(prog="capture-agent-result", add_help=True)
    parser.add_argument("--slot-directory", required=True, type=Path)
    parser.add_argument("--destination", required=True, type=Path)
    parser.add_argument("--expected-agent-uid", required=True, type=int)
    parser.add_argument("--runner-uid", required=True, type=int)
    parser.add_argument("--runner-gid", required=True, type=int)
    return parser


def main(argv: list[str] | None = None) -> int:
    try:
        args = build_parser().parse_args(argv)
        if os.geteuid() != 0 or args.expected_agent_uid == 0:
            raise CaptureRejected
        capture_agent_result(
            slot_directory=args.slot_directory,
            destination=args.destination,
            expected_agent_uid=args.expected_agent_uid,
            runner_uid=args.runner_uid,
            runner_gid=args.runner_gid,
        )
    except Exception:  # noqa: BLE001 - never disclose Agent-controlled failures.
        print("capture-agent-result: rejected input", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
