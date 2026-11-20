"""Read-only plans and authorized capacity checks have different guarantees."""

import importlib.util
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

SCRIPT = Path(__file__).parents[1] / ".agents/skills/harbor-task-validator/scripts/preflight_task.py"
spec = importlib.util.spec_from_file_location("mac_capacity_preflight", SCRIPT)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
IMAGE = "sha256:" + "a" * 64
DF = "Filesystem 1024-blocks Used Available Capacity Mounted on\noverlay 100 10 90 10% /\n"


def fake_docker(monkeypatch, *, output=DF, fail=None):
    calls = []

    def run(cmd, **kwargs):
        calls.append(cmd)
        if fail and cmd[1] == fail[0]:
            raise fail[1]
        if cmd[1] == "info":
            value = "/var/lib/docker\n"
        elif cmd[1] == "image":
            value = IMAGE + "\n"
        else:
            value = output
        return subprocess.CompletedProcess(cmd, 0, value, "")

    monkeypatch.setattr(module, "run", run)
    return calls


def test_mac_default_planner_stays_read_only_and_pending(monkeypatch):
    monkeypatch.setattr(module.sys, "platform", "darwin")
    calls = fake_docker(monkeypatch)
    monkeypatch.setattr(module.shutil, "disk_usage", lambda _: pytest.fail("do not guess host disk path"))
    assert module.docker_root_and_free() == (Path("/var/lib/docker"), None)
    assert all(cmd[:2] == ["docker", "info"] for cmd in calls)


def test_linux_default_uses_local_daemon_filesystem(monkeypatch):
    monkeypatch.setattr(module.sys, "platform", "linux")
    calls = fake_docker(monkeypatch)
    paths = []

    def usage(path):
        paths.append(path)
        return SimpleNamespace(free=9000)

    monkeypatch.setattr(module.shutil, "disk_usage", usage)
    assert module.docker_root_and_free()[1] == 9000
    assert paths == [Path("/var/lib/docker")]
    assert len(calls) == 1


@pytest.mark.parametrize("output", [DF, "Filesystem           1K-blocks      Used Available Use% Mounted on\noverlay 100 10 90 10% /\n"])
@pytest.mark.parametrize("host_free", [20 * 1024, 120 * 1024])
def test_probe_limits_headroom_by_host_and_vm(monkeypatch, tmp_path, output, host_free):
    monkeypatch.setattr(module.sys, "platform", "darwin")
    calls = fake_docker(monkeypatch, output=output)
    paths = []

    def usage(path):
        paths.append(path)
        return SimpleNamespace(free=host_free)

    monkeypatch.setattr(module.shutil, "disk_usage", usage)
    assert module.docker_root_and_free("trusted:cached", tmp_path)[1] == min(90 * 1024, host_free)
    assert paths == [tmp_path.resolve()]
    launch = next(cmd for cmd in calls if cmd[1] == "run")
    assert launch[-3:] == [IMAGE, "-Pk", "/"]
    assert launch[launch.index("--network") + 1] == "none"
    assert launch[launch.index("--cap-drop") + 1] == "ALL"
    assert "--read-only" in launch and "--privileged" not in launch
    assert calls[-1] == ["docker", "rm", "-f", launch[launch.index("--name") + 1]]


def test_mac_vm_probe_alone_is_not_sufficient(monkeypatch):
    monkeypatch.setattr(module.sys, "platform", "darwin")
    fake_docker(monkeypatch)
    monkeypatch.setattr(module.shutil, "disk_usage", lambda _: pytest.fail("do not guess host disk path"))
    assert module.docker_root_and_free("trusted:cached")[1] is None


def test_backing_path_must_exist_before_probe(monkeypatch, tmp_path):
    calls = fake_docker(monkeypatch)
    with pytest.raises(module.PreflightError, match="supplied Docker backing filesystem"):
        module.docker_root_and_free("trusted:cached", tmp_path / "missing.raw")
    assert not any(cmd[1] == "run" for cmd in calls)


@pytest.mark.parametrize("output", ["broken", "Filesystem blocks used avail percent mount\noverlay 100 10 negative 10% /\n"])
def test_bad_capacity_output_cleans_up(monkeypatch, output):
    calls = fake_docker(monkeypatch, output=output)
    with pytest.raises(module.PreflightError, match="expected POSIX df"):
        module.probe_daemon_free("trusted:cached")
    assert calls[-1][1] == "rm"


@pytest.mark.parametrize("stage,error,message", [
    ("image", subprocess.CalledProcessError(1, ["docker", "image", "inspect"]), "image is unavailable"),
    ("image", subprocess.TimeoutExpired(["docker", "image", "inspect"], 20), "image is unavailable"),
    ("run", subprocess.CalledProcessError(127, ["docker", "run"]), "probe failed or timed out"),
    ("run", subprocess.TimeoutExpired(["docker", "run"], 20), "probe failed or timed out"),
])
def test_capacity_errors_have_specific_scope(monkeypatch, stage, error, message):
    calls = fake_docker(monkeypatch, fail=(stage, error))
    with pytest.raises(module.PreflightError, match=message):
        module.probe_daemon_free("trusted:cached")
    assert (calls[-1][1] == "rm") == (stage == "run")


def test_cleanup_failure_names_only_the_temporary_probe(monkeypatch):
    fake_docker(monkeypatch, fail=("rm", subprocess.TimeoutExpired(["docker", "rm"], 10)))
    with pytest.raises(module.PreflightError, match="cleanup could not be verified; inspect temporary container rsi-capacity-"):
        module.probe_daemon_free("trusted:cached")


def test_probe_requires_explicit_authorization(monkeypatch):
    monkeypatch.setattr(module.sys, "argv", ["preflight", "/unused", "--required-free-gb", "1", "--docker-capacity-probe-image", "trusted:cached"])
    monkeypatch.setattr(module, "run", lambda *a, **k: pytest.fail("Docker must not be touched"))
    with pytest.raises(module.PreflightError, match="requires --acknowledge-authorized"):
        module.main()


@pytest.mark.parametrize("execute", [False, True])
def test_cli_renders_pending_plan_but_refuses_execution(monkeypatch, tmp_path, capsys, execute):
    (tmp_path / "task.toml").write_text('[environment]\nworkdir="/workspace"\ndocker_image="trusted:cached"\n')
    monkeypatch.setattr(module.sys, "platform", "darwin")
    argv = ["preflight", str(tmp_path), "--required-free-gb", "1"]
    if execute:
        argv += ["--execute", "--acknowledge-authorized"]
    monkeypatch.setattr(module.sys, "argv", argv)
    calls = fake_docker(monkeypatch)
    if execute:
        with pytest.raises(module.PreflightError, match="capacity is pending"):
            module.main()
    else:
        assert module.main() == 0
    output = capsys.readouterr().out
    assert "Environment preflight plan" in output and "Disk status: PENDING" in output
    assert all(cmd[1] == "info" for cmd in calls)
