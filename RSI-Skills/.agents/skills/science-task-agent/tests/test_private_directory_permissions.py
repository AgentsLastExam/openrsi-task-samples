"""Actual uid permission probes; all candidates and model answers are synthetic."""
from __future__ import annotations

import json
import os
import shutil
import tempfile
from dataclasses import replace
from pathlib import Path
from unittest import mock

import pytest

from test_science_judge import IS_ROOT, SUPPORTED, ToyTask, sj


pytestmark = pytest.mark.skipif(not (SUPPORTED and IS_ROOT), reason="needs root on Linux")


@pytest.fixture
def task():
    with tempfile.TemporaryDirectory(prefix="permission-round-", dir="/tmp") as directory:
        root = Path(directory)
        root.chmod(0o755)
        toy = ToyTask(root / "task")
        toy.logs.mkdir()
        toy.plan({"audit": "clear", "R01": "pass", "R02": "pass"})
        yield toy


def assert_blocked(task, status, output):
    assert status == 2, output
    error = task.read("review-error.json")
    assert error["code"] == "infrastructure"
    assert error["stage"] == "validate"
    assert not (task.logs / "reward.json").exists()
    assert not (task.logs / "bundle.json").exists()
    assert not (task.logs / "frozen").exists()
    assert task.calls() == []
    assert list(task.logs.glob(".permissions-*")) == []
    assert list(task.tmp.iterdir()) == []


def test_linux_permissions_and_cleanup(task):
    for uid in (task.config().route_uid_base, sj.AGENT_UIDS.start):
        report = sj._private_directory_self_test(task.config(), uid)
        assert report["passed"]
        assert report["uid"] == uid
        assert report["control_read"] == report["control_write"] == "ok"
        assert report["private_list"] == "EACCES"
        assert report["file_read"] == "EACCES"
    assert list(task.logs.iterdir()) == []
    assert list(task.tmp.iterdir()) == []


def test_root_private_logs_parent_is_allowed(task):
    task.logs.chmod(0o700)
    assert sj._private_directory_self_test(task.config(), sj.AGENT_UIDS.start)["passed"]
    assert list(task.logs.iterdir()) == []


def test_private_outputs_on_one_device_are_deduplicated(task):
    reports = sj._private_output_self_tests(task.config())
    assert len(reports) == 2
    assert all(p["private_output_paths"] == [str(task.logs), str(task.tmp)] for p in reports)
    assert all(p["device"] == task.logs.stat().st_dev for p in reports)


def test_private_tmp_on_another_device_is_actually_probed(task):
    alternate = Path("/dev/shm")
    if not alternate.is_dir() or alternate.stat().st_dev == task.logs.stat().st_dev:
        pytest.skip("needs a second writable filesystem")
    with tempfile.TemporaryDirectory(prefix="permission-tmp-", dir=alternate) as directory:
        Path(directory).chmod(0o755)
        config = replace(task.config(), tmp_dir=directory)
        reports = sj._private_output_self_tests(config)
        assert len(reports) == 4
        assert {p["device"] for p in reports} == {task.logs.stat().st_dev, alternate.stat().st_dev}
        assert all(p["passed"] for p in reports)
        original = sj.run_isolated

        def expose_tmp(argv, **kwargs):
            probe = Path(argv[-2])
            if probe.parent == Path(directory):
                (probe / "private").chmod(0o777)
            return original(argv, **kwargs)

        with mock.patch.object(sj, "run_isolated", side_effect=expose_tmp):
            status, output = task.run(config)
        assert_blocked(task, status, output)
        assert str(directory) in output
        assert list(Path(directory).iterdir()) == []


@pytest.mark.parametrize("field", ["tests_dir", "trajectory_dir", "workdir"])
def test_writable_input_device_is_probed_before_execution(task, field):
    alternate = Path("/dev/shm")
    if not alternate.is_dir() or alternate.stat().st_dev == task.logs.stat().st_dev:
        pytest.skip("needs a second writable filesystem")
    with tempfile.TemporaryDirectory(prefix="permission-input-", dir=alternate) as directory:
        target = Path(directory)
        target.chmod(0o755)
        shutil.copytree(Path(getattr(task.config(), field)), target, dirs_exist_ok=True)
        config = replace(task.config(), **{field: directory})
        reports = sj._private_output_self_tests(config)
        matching = [r for r in reports if r["device"] == target.stat().st_dev]
        assert len(matching) == 2
        assert all(r["protected_paths"] == [directory] for r in matching)
        assert all(r["private_output_paths"] == [] for r in matching)
        original = sj.run_isolated

        def expose_input(argv, **kwargs):
            probe = Path(argv[-2])
            if probe.parent == target:
                (probe / "private").chmod(0o777)
            return original(argv, **kwargs)

        with mock.patch.object(sj, "run_isolated", side_effect=expose_input):
            status, output = task.run(config)
        assert_blocked(task, status, output)
        assert str(target) in output
        assert list(target.glob(".permissions-*")) == []


def test_same_device_records_every_protected_root(task):
    reports = sj._private_output_self_tests(task.config())
    assert len(reports) == 2
    expected = [str(getattr(task.config(), field)) for field in (
        "logs_dir", "tmp_dir", "tests_dir", "trajectory_dir", "workdir",
    )]
    assert all(r["protected_paths"] == expected for r in reports)


def test_actual_writable_tests_tmpfs_preserves_procedure(task):
    """Match the public Docker Judge's root-owned staged /tests tmpfs."""
    alternate = Path("/dev/shm")
    if not alternate.is_dir() or alternate.stat().st_dev == task.logs.stat().st_dev:
        pytest.skip("needs a second writable filesystem")
    with tempfile.TemporaryDirectory(prefix="staged-tests-", dir=alternate) as directory:
        target = Path(directory)
        shutil.copytree(task.tests, target, dirs_exist_ok=True)
        target.chmod(0o755)
        for path in target.iterdir():
            path.chmod(0o644)
        assert not os.statvfs(target).f_flag & os.ST_RDONLY
        before = {str(p): p.read_bytes() for p in target.iterdir()}
        code = """import errno,json,os,sys
result={}
for path in sys.argv[1:]:
    try:
        fd=os.open(path,os.O_WRONLY)
    except OSError as error:
        result[path]=errno.errorcode.get(error.errno,str(error.errno))
    else:
        os.close(fd)
        result[path]='writable'
print(json.dumps(result))
"""
        config = replace(task.config(), tests_dir=directory)
        for uid in (config.route_uid_base, sj.AGENT_UIDS.start):
            with tempfile.TemporaryDirectory(dir=task.tmp) as capture_dir:
                capture = Path(capture_dir)
                capture.chmod(0o755)
                run = sj.run_isolated(
                    [sj.sys.executable, "-I", "-B", "-c", code, *before],
                    cwd=capture, env={"PATH": sj.ROUTE_PATH},
                    isolation=sj.Isolation(sj.Limits(cpu_seconds=5), uid=uid, timeout_sec=10),
                    capture_dir=capture, capture_bytes=1 << 16,
                )
            assert run["exit_code"] == 0, run
            assert not run["timed_out"] and not run["output_truncated"]
            assert set(json.loads(run["stdout"]).values()) == {"EACCES"}
        status, output = task.run(config)
        assert status == 0, output
        assert task.read("reward.json") == {"reward": 2}
        reports = task.read("bundle.json")["execution_isolation"]["private_directory_permissions"]
        assert len([r for r in reports if r["device"] == target.stat().st_dev]) == 2
        assert before == {str(p): p.read_bytes() for p in target.iterdir()}


def test_actual_readonly_inputs_are_not_used_as_probe_scratch(task):
    """Mount a seeded ToyTask at RSI_TEST_READONLY_INPUT_ROOT with :ro.

    Kernel mount flags and real low-UID open attempts must agree. No input
    chmod/chown, truncation or scratch writes are used to simulate read-only.
    """
    mount = os.environ.get("RSI_TEST_READONLY_INPUT_ROOT")
    if not mount:
        pytest.skip("no actual readonly input mount supplied")
    root = Path(mount)
    config = replace(task.config(), tests_dir=str(root / "tests"),
                     trajectory_dir=str(root / "agent"), workdir=str(root / "work"))
    paths = [Path(config.tests_dir), Path(config.trajectory_dir), Path(config.workdir)]
    before = {str(p): p.read_bytes() for path in paths for p in path.rglob("*") if p.is_file()}
    assert all(os.statvfs(path).f_flag & os.ST_RDONLY for path in paths)
    reports = sj._private_output_self_tests(config)
    readonly = [r for r in reports if r["mode"] == "readonly_mount"]
    assert {r["path"] for r in readonly} == {str(p) for p in paths}
    probes = [r for r in reports if r["mode"] == "uid_permissions"]
    assert all(not set(r["protected_paths"]) & {str(p) for p in paths} for r in probes)
    code = """import errno,json,os,sys
result={}
for path in sys.argv[1:]:
    try:
        fd=os.open(path,os.O_WRONLY)
    except OSError as error:
        result[path]=errno.errorcode.get(error.errno,str(error.errno))
    else:
        os.close(fd)
        result[path]='writable'
print(json.dumps(result))
"""
    for uid in (config.route_uid_base, sj.AGENT_UIDS.start):
        with tempfile.TemporaryDirectory(dir=task.tmp) as directory:
            capture = Path(directory)
            capture.chmod(0o755)
            run = sj.run_isolated(
                [sj.sys.executable, "-I", "-B", "-c", code, *before],
                cwd=capture, env={"PATH": sj.ROUTE_PATH},
                isolation=sj.Isolation(sj.Limits(cpu_seconds=5), uid=uid, timeout_sec=10),
                capture_dir=capture, capture_bytes=1 << 16,
            )
        assert run["exit_code"] == 0, run
        assert not run["timed_out"] and not run["output_truncated"]
        assert set(json.loads(run["stdout"]).values()) <= {"EROFS", "EACCES", "EPERM"}
    status, output = task.run(config)
    assert status == 0, output
    assert task.read("reward.json") == {"reward": 2}
    assert before == {str(p): p.read_bytes() for path in paths for p in path.rglob("*") if p.is_file()}


def test_failed_permissions_stop_before_checker_or_model_and_remove_stale_reward(task):
    (task.logs / "reward.json").write_text('{"reward":2}')
    original = sj.run_isolated

    def exposed_mount(argv, **kwargs):
        # Emulate a filesystem exposing private objects, then perform real I/O
        # as the low-privilege uid. No scripted model verdict can rescue it.
        root = Path(argv[-2])
        (root / "private").chmod(0o777)
        (root / "secret").chmod(0o666)
        return original(argv, **kwargs)

    with mock.patch.object(sj, "run_isolated", side_effect=exposed_mount):
        status, output = task.run()
    assert_blocked(task, status, output)
    assert "private_list gave ok" in output
    assert "file_write gave ok" in output
    assert "host-shared mounts" in output


@pytest.mark.parametrize("field,value", [
    ("private_list", "ok"), ("private_read", "ok"), ("private_create", "ok"),
    ("file_read", "ok"), ("file_write", "ok"), ("private_read", "ENOENT"),
    ("control_read", "EACCES"), ("control_write", "EACCES"),
    ("uid", 0), ("groups", [0]),
])
def test_every_operation_and_positive_control_is_required(task, field, value):
    original = sj.run_isolated

    def altered_report(*args, **kwargs):
        run = original(*args, **kwargs)
        report = json.loads(run["stdout"])
        report[field] = value
        return {**run, "stdout": json.dumps(report)}

    with mock.patch.object(sj, "run_isolated", side_effect=altered_report):
        status, output = task.run()
    assert_blocked(task, status, output)


@pytest.mark.parametrize("change", [
    {"stdout": "not JSON"}, {"stdout": "[]"}, {"stdout": "{}"},
    {"exit_code": 1}, {"exit_code": -9}, {"timed_out": True},
    {"output_truncated": True}, {"exec_error": "missing executable"},
])
def test_incomplete_probe_cannot_pass(task, change):
    original = sj.run_isolated

    def incomplete(*args, **kwargs):
        return {**original(*args, **kwargs), **change}

    with mock.patch.object(sj, "run_isolated", side_effect=incomplete):
        status, output = task.run()
    assert_blocked(task, status, output)


def test_successful_round_records_both_uid_probes(task):
    status, output = task.run()
    assert status == 0, output
    assert task.read("reward.json") == {"reward": 2}
    isolation = task.read("bundle.json")["execution_isolation"]
    probes = isolation["private_directory_permissions"]
    assert [p["uid"] for p in probes] == [task.config().route_uid_base, sj.AGENT_UIDS.start]
    assert all(p["passed"] for p in probes)
    # The 9.4 records sit beside the probes.
    assert (isolation["mode"], isolation["namespaces"], isolation["userns"]) == ("uid", [], None)
    assert isolation["judge_netns"] == task.environ().get(sj.NETNS_ENV)


def test_current_user_smoke_does_not_claim_uid_permission_acceptance(task):
    with mock.patch.object(sj, "_private_directory_self_test", side_effect=AssertionError("uid-only probe")):
        status = sj.run_judge(task.config(), environ=task.environ(), isolation="current_user")
    assert status == 0
    assert "private_directory_permissions" not in task.read("bundle.json")["execution_isolation"]


def test_actual_logs_mount(task):
    """Opt-in integration test with a real bind mount or Linux volume/tmpfs.

    Set RSI_TEST_LOGS_MOUNT to the mounted directory; set
    RSI_TEST_LOGS_EXPECT=blocked for a known permission-breaking mount, or
    passed for a Linux filesystem. This is test configuration, not a Judge
    fallback. All model responses remain scripted.
    """
    mount = os.environ.get("RSI_TEST_LOGS_MOUNT")
    if not mount:
        pytest.skip("no external logs mount supplied")
    expected = os.environ.get("RSI_TEST_LOGS_EXPECT")
    assert expected in {"blocked", "passed"}
    with tempfile.TemporaryDirectory(prefix="judge-logs-", dir=mount) as directory:
        task.logs = Path(directory)
        task.logs.chmod(0o755)
        status, output = task.run(replace(task.config(), logs_dir=directory))
        if expected == "blocked":
            assert_blocked(task, status, output)
            assert "does not enforce private-directory permissions" in output
        else:
            assert status == 0, output
            assert task.read("reward.json") == {"reward": 2}
            reports = task.read("bundle.json")["execution_isolation"]["private_directory_permissions"]
            expected_devices = {p.stat().st_dev for p in (
                task.logs, task.tmp, task.tests, task.agent, task.work,
            )}
            assert len(reports) == 2 * len(expected_devices)
            assert {r["device"] for r in reports} == expected_devices
            assert all(r["passed"] and r["mode"] == "uid_permissions" for r in reports)
