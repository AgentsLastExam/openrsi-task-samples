import argparse
import subprocess
from types import SimpleNamespace
from pathlib import Path

import pytest

from automation.runner import storage


def _usage(*, free=40 * storage.GIB, free_inodes=100_000, inodes=200_000):
    return SimpleNamespace(
        f_frsize=4096, f_bavail=free // 4096, f_bfree=100 * storage.GIB // 4096,
        f_favail=free_inodes, f_files=inodes,
    )


def _guard(monkeypatch, usages):
    calls = []

    def info(argv, **kwargs):
        calls.append(argv)
        assert kwargs["timeout"] == 30
        return subprocess.CompletedProcess(argv, 0, "/srv/docker\n", "")

    monkeypatch.setattr(storage.subprocess, "run", info)
    monkeypatch.setattr(storage.os, "statvfs", lambda path: usages[str(path)])
    return storage.RunnerStorageGuard(Path("/archive")), calls


def test_guard_uses_actual_docker_filesystem_and_unprivileged_free_blocks(monkeypatch):
    usages = {"/srv/docker": _usage(free=230 * 1024**2), "/archive": _usage()}
    guard, calls = _guard(monkeypatch, usages)
    with pytest.raises(storage.LauncherError, match=r"Docker.*0.22 GiB.*queued jobs"):
        guard()
    # Freeing space resumes without rebuilding the guard or querying Docker again.
    usages["/srv/docker"] = _usage()
    guard()
    assert calls == [["docker", "info", "--format", "{{.DockerRootDir}}"]]


def test_archive_disk_is_checked_separately(monkeypatch):
    guard, _ = _guard(monkeypatch, {
        "/srv/docker": _usage(), "/archive": _usage(free=storage.GIB // 2),
    })
    with pytest.raises(storage.LauncherError, match="archive/recovery"):
        guard()


def test_custom_recovery_filesystem_is_checked(monkeypatch):
    guard, _ = _guard(monkeypatch, {
        "/srv/docker": _usage(), "/archive": _usage(),
        "/checkpoints": _usage(free=0),
    })
    guard.recovery_root = Path("/checkpoints")
    with pytest.raises(storage.LauncherError, match=r"recovery storage at /checkpoints"):
        guard()


def test_inode_exhaustion_blocks_launch_even_with_free_bytes(monkeypatch):
    guard, _ = _guard(monkeypatch, {
        "/srv/docker": _usage(free_inodes=0), "/archive": _usage(),
    })
    with pytest.raises(storage.LauncherError, match="0 inodes available"):
        guard()


def test_filesystem_without_inode_accounting_is_supported(monkeypatch):
    guard, _ = _guard(monkeypatch, {
        "/srv/docker": _usage(inodes=0, free_inodes=0), "/archive": _usage(),
    })
    guard()


@pytest.mark.parametrize("failure", [PermissionError(), subprocess.TimeoutExpired("docker", 30)])
def test_unavailable_docker_storage_fails_closed(monkeypatch, failure):
    def fail(*args, **kwargs):
        raise failure
    monkeypatch.setattr(storage.subprocess, "run", fail)
    with pytest.raises(storage.LauncherError, match="storage location is unavailable"):
        storage.RunnerStorageGuard(Path("/archive"))()


def test_uninspectable_storage_keeps_jobs_queued(monkeypatch):
    guard, _ = _guard(monkeypatch, {})
    def fail(path):
        raise PermissionError()
    monkeypatch.setattr(storage.os, "statvfs", fail)
    with pytest.raises(storage.LauncherError, match="cannot inspect Docker storage"):
        guard()


@pytest.mark.parametrize("value", ["0", "-1", "nan", "inf", "8193"])
def test_invalid_storage_threshold_is_rejected(value):
    with pytest.raises(argparse.ArgumentTypeError):
        storage.minimum_free_gib(value)


def test_storage_threshold_accepts_gib_fraction():
    assert storage.minimum_free_gib("24.5") == 24.5
