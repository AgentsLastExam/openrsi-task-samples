"""Kernel process identity must distinguish exit, PID reuse and denied inspection."""
import ctypes
import errno
import importlib.util
import os
from pathlib import Path
import subprocess
import sys
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

SCRIPT = Path(__file__).parents[1] / ".agents/skills/rsi-task-runner/scripts/publish_run_logs.py"
sys.path.insert(0, str(SCRIPT.parent))
try:
    spec = importlib.util.spec_from_file_location("publication_process_identity", SCRIPT)
    publisher = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(publisher)
finally:
    sys.path.pop(0)


def darwin_query(monkeypatch, *, status=2, pid=123, sec=10, usec=20,
                 size=None, error=0):
    def query(requested_pid, flavor, argument, buffer, requested_size):
        assert (requested_pid, flavor, argument) == (123, 3, 0)
        assert requested_size == 136  # proc_bsdinfo public ABI
        record = buffer._obj
        record.pid, record.status = pid, status
        record.start_sec, record.start_usec = sec, usec
        ctypes.set_errno(error)
        return requested_size if size is None else size
    monkeypatch.setattr(publisher.ctypes, "CDLL", lambda *a, **kw:
                        SimpleNamespace(proc_pidinfo=Mock(side_effect=query)))
    monkeypatch.setattr(publisher.sys, "platform", "darwin")


def test_darwin_identity_detects_reuse_within_same_second(monkeypatch):
    darwin_query(monkeypatch, usec=20)
    first = publisher._process_identity(123)
    darwin_query(monkeypatch, usec=21)
    assert publisher._process_identity(123) != first


def test_darwin_zombie_and_reaped_pid_are_stopped(monkeypatch):
    darwin_query(monkeypatch, status=5)
    assert publisher._process_identity(123) is None
    darwin_query(monkeypatch, size=0, error=errno.ESRCH)
    assert publisher._process_identity(123) is None


@pytest.mark.parametrize("options", [
    {"size": 0, "error": errno.EPERM},
    {"size": 0, "error": 0},
    {"size": 135},
    {"pid": 124},
])
def test_failed_inspection_cannot_be_mistaken_for_exit(monkeypatch, options):
    darwin_query(monkeypatch, **options)
    with pytest.raises(publisher.PublicationError, match="cannot inspect"):
        publisher._process_identity(123)


@pytest.mark.skipif(sys.platform not in ("linux", "darwin"), reason="Linux/macOS runtime")
def test_native_running_child_zombie_and_exit():
    identity = publisher._process_identity(os.getpid())
    assert identity is not None
    assert publisher._process_identity(os.getpid()) == identity
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(.2)"])
    try:
        assert publisher._process_identity(child.pid) is not None
        # Do not poll or wait yet: the watcher must recognize an unreaped zombie.
        deadline = time.monotonic() + 5
        while publisher._process_identity(child.pid) is not None:
            assert time.monotonic() < deadline
            time.sleep(.02)
        child.wait(timeout=5)
        assert publisher._process_identity(child.pid) is None
    finally:
        if child.poll() is None:
            child.kill()
        child.wait(timeout=5)
