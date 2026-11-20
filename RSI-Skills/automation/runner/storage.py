"""Keep queued work off a host whose runner filesystems are nearly full."""

from __future__ import annotations

import math
import os
import subprocess
from pathlib import Path

from automation.runner.launch_ephemeral import LauncherError

GIB = 1024**3
MINIMUM_FREE_INODES = 10_000


def minimum_free_gib(value: str) -> float:
    import argparse

    number = float(value)
    if not math.isfinite(number) or not 1 <= number <= 8192:
        raise argparse.ArgumentTypeError("minimum free storage must be between 1 and 8192 GiB")
    return number


class RunnerStorageGuard:
    def __init__(self, archive_root: Path, *, minimum_free_gib: float = 20, recovery_root: Path | None = None):
        self.archive_root = archive_root
        self.recovery_root = recovery_root
        self.minimum_free_bytes = int(minimum_free_gib * GIB)
        self.docker_root: Path | None = None

    def _docker_root(self) -> Path:
        if self.docker_root is None:
            try:
                result = subprocess.run(
                    ["docker", "info", "--format", "{{.DockerRootDir}}"],
                    check=False, capture_output=True, text=True, timeout=30,
                )
            except (OSError, subprocess.TimeoutExpired):
                raise LauncherError("runner launches paused: Docker storage location is unavailable") from None
            root = result.stdout.strip()
            if result.returncode or not root.startswith("/") or "\n" in root:
                raise LauncherError("runner launches paused: Docker storage location is invalid")
            self.docker_root = Path(root)
        return self.docker_root

    def __call__(self) -> None:
        paths = [
            ("Docker", self._docker_root(), self.minimum_free_bytes),
            ("archive/recovery", self.archive_root, GIB),
        ]
        if self.recovery_root is not None:
            paths.append(("recovery", self.recovery_root, GIB))
        for label, path, minimum in paths:
            try:
                usage = os.statvfs(path)
            except OSError:
                raise LauncherError(f"runner launches paused: cannot inspect {label} storage at {path}") from None
            # Use the space available to an unprivileged runner, excluding the
            # filesystem's root-only reserve. ENOSPC can also mean no inodes.
            free_bytes = usage.f_bavail * usage.f_frsize
            free_inodes = usage.f_favail
            if free_bytes < minimum or (usage.f_files and free_inodes < MINIMUM_FREE_INODES):
                raise LauncherError(
                    f"runner launches paused: {label} storage at {path} has "
                    f"{free_bytes / GIB:.2f} GiB and {free_inodes} inodes available; "
                    f"requires {minimum / GIB:g} GiB and {MINIMUM_FREE_INODES} inodes; "
                    "queued jobs will resume after space is restored"
                )
