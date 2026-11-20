from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from automation.runner.archive_dry_run import ArchiveError, archive_dry_run


def test_archive_copies_tree_and_normalizes_permissions(tmp_path: Path) -> None:
    source = tmp_path / "proposed-state"
    (source / "agent").mkdir(parents=True)
    result_file = source / "agent" / "assumptions.md"
    result_file.write_text("ready\n", encoding="utf-8")
    source.chmod(0o755)
    result_file.chmod(0o644)
    archive_root = tmp_path / "runs"
    archive_root.mkdir(mode=0o700)

    result = archive_dry_run(
        source,
        archive_root,
        "123",
        "2",
        os.getuid(),
        os.getgid(),
    )

    copied = result / "agent" / "assumptions.md"
    assert result == archive_root / "123-2"
    assert copied.read_text(encoding="utf-8") == "ready\n"
    assert stat.S_IMODE(result.stat().st_mode) == 0o700
    assert stat.S_IMODE((result / "agent").stat().st_mode) == 0o700
    assert stat.S_IMODE(copied.stat().st_mode) == 0o600
    assert result.stat().st_uid == os.getuid()
    assert result.stat().st_gid == os.getgid()
    assert list(archive_root.glob(".*.partial-*")) == []


@pytest.mark.parametrize("forbidden", ["auth.json", ".codex/auth.json"])
def test_archive_rejects_credentials(tmp_path: Path, forbidden: str) -> None:
    source = tmp_path / "source"
    target = source / forbidden
    target.parent.mkdir(parents=True)
    target.write_text("secret", encoding="utf-8")
    archive_root = tmp_path / "runs"
    archive_root.mkdir()

    with pytest.raises(ArchiveError, match="credential"):
        archive_dry_run(
            source,
            archive_root,
            "1",
            "1",
            os.getuid(),
            os.getgid(),
        )

    assert not (archive_root / "1-1").exists()
    assert list(archive_root.glob(".*.partial-*")) == []


def test_archive_rejects_symlink(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "link").symlink_to(tmp_path)
    archive_root = tmp_path / "runs"
    archive_root.mkdir()

    with pytest.raises(ArchiveError, match="symlink"):
        archive_dry_run(
            source,
            archive_root,
            "1",
            "1",
            os.getuid(),
            os.getgid(),
        )


def test_archive_refuses_existing_destination(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    archive_root = tmp_path / "runs"
    archive_root.mkdir()
    destination = archive_root / "1-1"
    destination.mkdir()
    sentinel = destination / "keep"
    sentinel.write_text("original", encoding="utf-8")

    with pytest.raises(ArchiveError, match="already exists"):
        archive_dry_run(
            source,
            archive_root,
            "1",
            "1",
            os.getuid(),
            os.getgid(),
        )

    assert sentinel.read_text(encoding="utf-8") == "original"


@pytest.mark.parametrize(
    ("run_id", "attempt", "message"),
    [
        ("../1", "1", "run id"),
        ("１", "1", "run id"),
        ("1", "0/1", "run attempt"),
    ],
)
def test_archive_rejects_invalid_run_leaf(
    tmp_path: Path,
    run_id: str,
    attempt: str,
    message: str,
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    archive_root = tmp_path / "runs"
    archive_root.mkdir()

    with pytest.raises(ArchiveError, match=message):
        archive_dry_run(
            source,
            archive_root,
            run_id,
            attempt,
            os.getuid(),
            os.getgid(),
        )


def test_archive_rejects_missing_source_and_symlink_root(tmp_path: Path) -> None:
    archive_root = tmp_path / "runs"
    archive_root.mkdir()
    with pytest.raises(ArchiveError, match="source"):
        archive_dry_run(
            tmp_path / "missing",
            archive_root,
            "1",
            "1",
            os.getuid(),
            os.getgid(),
        )

    source = tmp_path / "source"
    source.mkdir()
    archive_link = tmp_path / "runs-link"
    archive_link.symlink_to(archive_root, target_is_directory=True)
    with pytest.raises(ArchiveError, match="archive root"):
        archive_dry_run(
            source,
            archive_link,
            "1",
            "1",
            os.getuid(),
            os.getgid(),
        )
