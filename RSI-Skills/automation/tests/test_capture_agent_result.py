from __future__ import annotations

import os
import stat
from collections.abc import Callable
from pathlib import Path

import pytest

from automation.discussion_task.capture_agent_result import (
    MAX_FILE_BYTES,
    CaptureRejected,
    capture_agent_result,
    main,
)


def capture_paths(tmp_path: Path) -> tuple[Path, Path]:
    slot = tmp_path / "slot"
    slot.mkdir(mode=0o700)
    slot.chmod(0o700)
    controller = tmp_path / "controller"
    controller.mkdir(mode=0o700)
    controller.chmod(0o700)
    return slot, controller / "captured.json"


def capture(slot: Path, destination: Path) -> None:
    capture_agent_result(
        slot_directory=slot,
        destination=destination,
        expected_agent_uid=os.getuid(),
        runner_uid=os.getuid(),
        runner_gid=os.getgid(),
    )


def test_capture_agent_result_copies_one_regular_bounded_file(
    tmp_path: Path,
) -> None:
    slot, destination = capture_paths(tmp_path)
    source = slot / "result.json"
    source.write_bytes(b'{"status":"READY"}\n')
    source.chmod(0o600)

    capture(slot, destination)

    assert destination.read_bytes() == b'{"status":"READY"}\n'
    metadata = destination.stat(follow_symlinks=False)
    assert stat.S_ISREG(metadata.st_mode)
    assert stat.S_IMODE(metadata.st_mode) == 0o600
    assert metadata.st_uid == os.getuid()
    assert metadata.st_gid == os.getgid()


@pytest.mark.parametrize(
    "make_invalid",
    [
        pytest.param(
            lambda slot, outside: (slot / "result.json").symlink_to(outside),
            id="symlink",
        ),
        pytest.param(
            lambda slot, outside: os.mkfifo(slot / "result.json", mode=0o600),
            id="fifo",
        ),
        pytest.param(
            lambda slot, outside: os.link(outside, slot / "result.json"),
            id="hardlink",
        ),
        pytest.param(
            lambda slot, outside: (slot / "result.json").write_bytes(
                b"x" * (MAX_FILE_BYTES + 1)
            ),
            id="oversize",
        ),
    ],
)
def test_capture_agent_result_rejects_unsafe_source_types_without_destination(
    tmp_path: Path,
    make_invalid: Callable[[Path, Path], object],
) -> None:
    slot, destination = capture_paths(tmp_path)
    outside = tmp_path / "outside.json"
    outside.write_bytes(b'{"private":"sentinel"}\n')
    make_invalid(slot, outside)

    with pytest.raises(CaptureRejected):
        capture(slot, destination)

    assert not destination.exists()


def test_capture_agent_result_rejects_extra_slot_entry(tmp_path: Path) -> None:
    slot, destination = capture_paths(tmp_path)
    (slot / "result.json").write_bytes(b"{}\n")
    (slot / "extra").write_bytes(b"unexpected")

    with pytest.raises(CaptureRejected):
        capture(slot, destination)

    assert not destination.exists()


def test_capture_agent_result_rejects_existing_destination(tmp_path: Path) -> None:
    slot, destination = capture_paths(tmp_path)
    (slot / "result.json").write_bytes(b"{}\n")
    destination.write_bytes(b"controller-owned\n")

    with pytest.raises(CaptureRejected):
        capture(slot, destination)

    assert destination.read_bytes() == b"controller-owned\n"


def test_capture_cli_failure_is_generic_and_does_not_disclose_paths(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    slot, destination = capture_paths(tmp_path)
    private = "PRIVATE_CAPTURE_SENTINEL"
    (slot / "result.json").write_text(private, encoding="utf-8")

    code = main(
        [
            "--slot-directory",
            str(slot),
            "--destination",
            str(destination),
            "--expected-agent-uid",
            str(os.getuid()),
            "--runner-uid",
            str(os.getuid()),
            "--runner-gid",
            str(os.getgid()),
        ]
    )

    captured = capsys.readouterr()
    assert code == 1
    assert captured.out == ""
    assert captured.err == "capture-agent-result: rejected input\n"
    assert private not in captured.err
    assert str(slot) not in captured.err
    assert str(destination) not in captured.err
