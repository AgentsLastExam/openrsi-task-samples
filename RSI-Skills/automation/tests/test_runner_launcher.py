from __future__ import annotations

import configparser
import fcntl
import os
import shlex
import stat
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from automation.runner import launch_ephemeral as launcher
from automation.runner.launch_ephemeral import (
    LauncherError,
    RunnerConfig,
    docker_build_command,
    docker_run_command,
    run_once,
    validate_config,
)


ROOT = Path(__file__).resolve().parents[2]
SERVICE_UNIT = ROOT / "runner" / "rsi-task-worker.service"


def make_config(
    tmp_path: Path,
    *,
    auth: Path | None = None,
    archive_root: Path | None = None,
) -> RunnerConfig:
    auth_file = auth or tmp_path / "auth.json"
    if not auth_file.exists() and not auth_file.is_symlink():
        auth_file.write_text("{}\n", encoding="utf-8")
        auth_file.chmod(0o600)
    runs = archive_root or tmp_path / "runs"
    if not runs.exists() and not runs.is_symlink():
        runs.mkdir(mode=0o700)
    return RunnerConfig(
        repository="OpenRSI-Foundation/RSI-Skills",
        auth_file=auth_file,
        archive_root=runs,
    )


def _provider_config(tmp_path: Path) -> Path:
    provider = tmp_path / "provider.toml"
    provider.write_text(
        "model_provider = 'rsi-api'\n\n"
        "[model_providers.rsi-api]\n"
        "name = 'RSI API'\n"
        "base_url = 'https://api.example.invalid/v1'\n"
        "wire_api = 'responses'\n"
        "requires_openai_auth = true\n",
        encoding="utf-8",
    )
    provider.chmod(0o644)
    return provider


def test_optional_checkpoint_mount_rejects_symlink(tmp_path):
    config = make_config(tmp_path)
    root = tmp_path / "checkpoints"
    root.symlink_to(config.archive_root, target_is_directory=True)
    with pytest.raises(LauncherError, match="recovery"):
        validate_config(replace(config, recovery_root=root))


def test_runner_registration_command_has_finite_timeout(monkeypatch):
    def run(argv, **kwargs):
        assert kwargs["timeout"] == 30
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
    monkeypatch.setattr(launcher.subprocess,"run",run)
    with pytest.raises(LauncherError, match="timed out"):
        launcher._capture_command(["gh","api","repos/owner/repo/actions/runners/registration-token"])


@pytest.mark.parametrize("stderr,kind",[("gh: Server Error (HTTP 503)","transient"),("gh: Bad credentials (HTTP 401)","permanent"),("gh: Forbidden (HTTP 403)","permanent")])
def test_registration_failure_writes_only_sanitized_host_outbox(tmp_path,monkeypatch,stderr,kind):
    import json
    config=replace(make_config(tmp_path),launch_failure_file=tmp_path / "host-status.json")
    monkeypatch.setattr(launcher,"_capture_command",lambda argv:subprocess.CompletedProcess(argv,1,"secret-token",stderr))
    monkeypatch.setattr(launcher,"_stream_command",lambda *a,**kw:pytest.fail("must not register Docker after mint failure"))
    assert launcher.run_once(config,build_image=False)==1
    value=json.loads(config.launch_failure_file.read_text())
    assert value["kind"]==kind
    assert "secret-token" not in config.launch_failure_file.read_text()


def test_registration_honors_rate_limit_headers_in_durable_evidence(tmp_path,monkeypatch):
    import json
    config=replace(make_config(tmp_path),launch_failure_file=tmp_path / "host-status.json")
    output='HTTP/2.0 429 Too Many Requests\r\nRetry-After: 900\r\n\r\n'
    monkeypatch.setattr(launcher,"_capture_command",lambda argv:subprocess.CompletedProcess(argv,1,output,"gh: rate limit (HTTP 429)"))
    assert launcher.run_once(config,build_image=False)==1
    value=json.loads(config.launch_failure_file.read_text())
    assert value["kind"]=="transient"
    assert value["retry_after"]==900


def test_registration_header_only_403_rate_limit_stays_retryable(tmp_path, monkeypatch):
    import json
    config = replace(make_config(tmp_path), launch_failure_file=tmp_path / "host-status.json")
    monkeypatch.setattr(launcher.time, "time", lambda: 200)
    output = (
        "HTTP/2.0 403 Forbidden\r\nX-RateLimit-Remaining: 0\r\n"
        "X-RateLimit-Reset: 1100\r\n\r\n"
    )
    monkeypatch.setattr(launcher, "_capture_command", lambda argv: subprocess.CompletedProcess(
        argv, 1, output, "gh: Forbidden (HTTP 403)"))
    assert launcher.run_once(config, build_image=False) == 1
    value = json.loads(config.launch_failure_file.read_text())
    assert value["kind"] == "transient"
    assert value["retry_after"] == 900


def test_launcher_requires_owned_mode_0600_auth(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    config.auth_file.chmod(0o640)

    with pytest.raises(LauncherError, match="0600"):
        validate_config(config)


def test_launcher_rejects_symlink_auth(tmp_path: Path) -> None:
    target = tmp_path / "real-auth.json"
    target.write_text("{}\n", encoding="utf-8")
    target.chmod(0o600)
    link = tmp_path / "auth.json"
    link.symlink_to(target)

    with pytest.raises(LauncherError, match="regular file"):
        validate_config(make_config(tmp_path, auth=link))


def test_launcher_rejects_invalid_repository_and_archive_root(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    with pytest.raises(LauncherError, match="repository"):
        validate_config(
            RunnerConfig("OpenRSI-Foundation/RSI-Skills;echo", config.auth_file, config.archive_root)
        )
    config.archive_root.chmod(0o777)
    with pytest.raises(LauncherError, match="0700 or 0770"):
        validate_config(config)


@pytest.mark.parametrize(
    ("launcher_uid", "expected_build_arg"),
    [(1000, "RUNNER_UID=1001"), (1001, "RUNNER_UID=1000")],
)
def test_docker_build_chooses_runner_uid_distinct_from_launcher(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    launcher_uid: int,
    expected_build_arg: str,
) -> None:
    monkeypatch.setattr(launcher.os, "getuid", lambda: launcher_uid)

    command = docker_build_command(make_config(tmp_path))

    runner_uid_args = [
        command[index + 1]
        for index, argument in enumerate(command)
        if argument == "--build-arg"
        and command[index + 1].startswith("RUNNER_UID=")
    ]
    assert runner_uid_args == [expected_build_arg]


def test_docker_run_has_only_auth_and_archive_mounts(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    validate_config(config)

    command = docker_run_command(config)
    joined = "\n".join(command)

    assert command[:3] == ["docker", "run", "-i"]
    assert "--rm" in command
    assert "--cap-add=ALL" in command
    assert "--security-opt=seccomp=unconfined" in command
    assert "--security-opt=apparmor=unconfined" in command
    mounts = [
        command[index + 1]
        for index, argument in enumerate(command)
        if argument == "--volume"
    ]
    assert mounts == [
        f"{config.auth_file.resolve()}:/run/rsi-codex/auth.json:rw",
        f"{config.archive_root.resolve()}:/rsi-run-output:rw",
    ]
    assert all("_work" not in mount and "workspace" not in mount for mount in mounts)
    assert "/var/run/docker.sock" not in joined
    assert "registration-token" not in joined
    assert "self-hosted,Linux,X64,rsi-task-worker" in joined


def test_api_slot_mounts_readonly_provider_and_appends_exact_job_label(
    tmp_path: Path,
) -> None:
    provider = _provider_config(tmp_path)
    config = replace(
        make_config(tmp_path),
        runner_slot=4,
        provider_config=provider,
        job_label="rsi-task-run-12345-2",
    )

    validate_config(config)
    command = docker_run_command(config)
    mounts = [
        command[index + 1]
        for index, argument in enumerate(command)
        if argument == "--volume"
    ]

    assert mounts == [
        f"{config.auth_file.resolve()}:/run/rsi-codex/auth.json:rw",
        f"{config.archive_root.resolve()}:/rsi-run-output:rw",
        f"{provider.resolve()}:/run/rsi-codex/provider.toml:ro",
    ]
    assert (
        "RSI_RUNNER_LABELS=self-hosted,Linux,X64,rsi-task-worker,"
        "rsi-task-run-12345-2"
    ) in command
    assert "RSI_CODEX_PROVIDER_CONFIG=/run/rsi-codex/provider.toml" in command


def test_default_launcher_has_no_provider_overlay_or_job_label(tmp_path: Path) -> None:
    command = docker_run_command(make_config(tmp_path))
    joined = "\n".join(command)

    assert "/run/rsi-codex/provider.toml" not in joined
    assert "RSI_CODEX_PROVIDER_CONFIG" not in joined
    assert "RSI_RUNNER_LABELS=self-hosted,Linux,X64,rsi-task-worker" in command


def test_launcher_rejects_invalid_provider_and_job_label(tmp_path: Path) -> None:
    missing = tmp_path / "missing-provider.toml"
    with pytest.raises(LauncherError, match="provider configuration was missing"):
        validate_config(replace(make_config(tmp_path), provider_config=missing))

    provider = _provider_config(tmp_path)
    provider.chmod(0o600)
    with pytest.raises(LauncherError, match="mode 0644"):
        validate_config(replace(make_config(tmp_path), provider_config=provider))

    with pytest.raises(LauncherError, match="job label"):
        validate_config(replace(make_config(tmp_path), job_label="rsi-task-run-0-1"))


@pytest.mark.parametrize("slot", [4, 5, 6])
def test_launcher_accepts_api_pool_slots(tmp_path: Path, slot: int) -> None:
    validate_config(replace(make_config(tmp_path), runner_slot=slot))


def test_launcher_cli_accepts_provider_and_job_label() -> None:
    arguments = launcher._parser().parse_args(
        [
            "--repository",
            "OpenRSI-Foundation/RSI-Skills",
            "--auth-file",
            "/home/nsl/.codex-rsi-task-worker/slot-4/auth.json",
            "--archive-root",
            "/home/nsl/Yuetai/RSI_server/runner-runs/slot-4",
            "--runner-slot",
            "4",
            "--provider-config",
            "/home/nsl/.codex-rsi-task-worker/provider.toml",
            "--job-label",
            "rsi-task-run-12345-2",
        ]
    )

    assert arguments.runner_slot == 4
    assert arguments.provider_config == Path(
        "/home/nsl/.codex-rsi-task-worker/provider.toml"
    )
    assert arguments.job_label == "rsi-task-run-12345-2"


def test_docker_run_identifies_the_pool_slot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = replace(make_config(tmp_path), runner_slot=2)
    monkeypatch.setattr(launcher.socket, "gethostname", lambda: "NSL-W2")

    command = docker_run_command(config)

    expected = "rsi-task-worker-NSL-W2-slot-2"
    assert command[command.index("--name") + 1] == expected
    assert f"RSI_RUNNER_NAME={expected}" in command


def test_run_once_feeds_registration_token_only_to_docker_stdin(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = make_config(tmp_path)
    captured: list[list[str]] = []
    streamed: list[tuple[list[str], str | None, str | None]] = []

    def fake_capture(argv: list[str]) -> subprocess.CompletedProcess[str]:
        captured.append(argv)
        return subprocess.CompletedProcess(argv, 0, "short-lived-token\n", "")

    def fake_stream(
        argv: list[str],
        *,
        log_path: Path,
        input_text: str | None = None,
        secret: str | None = None,
        on_line=None,
    ) -> int:
        streamed.append((argv, input_text, secret))
        return 0

    monkeypatch.setattr(launcher, "_capture_command", fake_capture)
    monkeypatch.setattr(launcher, "_stream_command", fake_stream)

    assert run_once(config) == 0
    assert len(captured) == 1
    assert len(streamed) == 2
    assert streamed[0][1:] == (None, None)
    assert streamed[1][1:] == ("short-lived-token\n", "short-lived-token")
    all_arguments = "\n".join(arg for call, _, _ in streamed for arg in call)
    assert "short-lived-token" not in all_arguments
    assert "short-lived-token" not in capsys.readouterr().out


def test_stream_command_redacts_secret_in_terminal_and_log(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    log_path = tmp_path / "runner.log"
    command = [
        sys.executable,
        "-c",
        "print('prefix short-lived-token suffix')",
    ]

    assert (
        launcher._stream_command(
            command,
            log_path=log_path,
            secret="short-lived-token",
        )
        == 0
    )

    terminal = capsys.readouterr().out
    logged = log_path.read_text(encoding="utf-8")
    assert "short-lived-token" not in terminal
    assert "short-lived-token" not in logged
    assert "prefix [REDACTED] suffix" in terminal
    assert "prefix [REDACTED] suffix" in logged
    assert stat.S_IMODE(log_path.stat().st_mode) == 0o600


def test_run_once_rejects_concurrent_launcher(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    lock_path = config.archive_root / ".runner.lock"
    lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(LauncherError, match="already active"):
            run_once(config)
    finally:
        os.close(lock_fd)


def test_run_once_stops_before_registration_when_build_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = make_config(tmp_path)
    registration_called = False

    def fake_capture(argv: list[str]) -> subprocess.CompletedProcess[str]:
        nonlocal registration_called
        registration_called = True
        return subprocess.CompletedProcess(argv, 0, "unused\n", "")

    monkeypatch.setattr(launcher, "_capture_command", fake_capture)
    monkeypatch.setattr(launcher, "_stream_command", lambda *args, **kwargs: 17)

    assert run_once(config) == 17
    assert registration_called is False


def test_run_once_can_reuse_an_image_built_by_the_pool(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = make_config(tmp_path)
    streamed: list[list[str]] = []

    monkeypatch.setattr(
        launcher,
        "_capture_command",
        lambda argv: subprocess.CompletedProcess(argv, 0, "short-lived-token\n", ""),
    )

    def fake_stream(argv: list[str], **_: object) -> int:
        streamed.append(argv)
        return 0

    monkeypatch.setattr(launcher, "_stream_command", fake_stream)

    assert run_once(config, build_image=False) == 0
    assert len(streamed) == 1
    assert streamed[0][:3] == ["docker", "run", "-i"]


def test_run_continuously_replaces_runner_after_success_and_failure(
    tmp_path: Path,
) -> None:
    config = make_config(tmp_path)
    statuses = iter([0, 23])
    observed_runs: list[RunnerConfig] = []
    observed_delays: list[float] = []

    def fake_run_once(observed: RunnerConfig) -> int:
        observed_runs.append(observed)
        try:
            return next(statuses)
        except StopIteration:
            raise KeyboardInterrupt from None

    with pytest.raises(KeyboardInterrupt):
        launcher.run_continuously(
            config,
            restart_delay=7.0,
            run=fake_run_once,
            sleep=observed_delays.append,
        )

    assert observed_runs == [config, config, config]
    assert observed_delays == [7.0, 7.0]


def test_systemd_unit_runs_the_checked_in_launcher_continuously() -> None:
    parser = configparser.ConfigParser(interpolation=None)
    assert parser.read(SERVICE_UNIT) == [str(SERVICE_UNIT)]

    service = parser["Service"]
    command = shlex.split(service["ExecStart"])
    help_result = subprocess.run(
        [*command[:3], "--help"],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    verify_result = subprocess.run(
        ["systemd-analyze", "--user", "verify", str(SERVICE_UNIT)],
        check=False,
        capture_output=True,
        text=True,
    )

    assert help_result.returncode == 0, help_result.stdout + help_result.stderr
    assert verify_result.returncode == 0, verify_result.stdout + verify_result.stderr
    assert "User" not in service
    assert "Group" not in service
    assert service["Restart"] == "always"
    names = " ".join(
        f"rsi-task-worker-NSL-W2-slot-{slot}" for slot in range(1, 7)
    )
    assert service["ExecStartPre"] == f"-/usr/bin/docker rm --force {names}"
    assert service["ExecStop"] == f"-/usr/bin/docker stop --timeout 10 {names}"
    assert service["ExecStopPost"] == f"-/usr/bin/docker rm --force {names}"
    assert "Requires" not in parser["Unit"]
    assert "docker.service" not in parser["Unit"].get("After", "")
    assert parser["Install"]["WantedBy"] == "default.target"
    assert command[1:3] == ["-m", "automation.runner.launch_pool"]
    auth_files = [
        command[index + 1]
        for index, argument in enumerate(command)
        if argument == "--auth-file"
    ]
    assert auth_files == [
        "/home/nsl/.codex-rsi-task-worker/slot-1/auth.json",
        "/home/nsl/.codex-rsi-task-worker/slot-2/auth.json",
        "/home/nsl/.codex-rsi-task-worker/slot-3/auth.json",
    ]
    assert command[command.index("--archive-root") + 1] == (
        "/home/nsl/Yuetai/RSI_server/runner-runs"
    )
    assert command[command.index("--restart-delay") + 1] == "5"
    assert [command[i + 1] for i, arg in enumerate(command) if arg == "--api-auth-file"] == [
        "/home/nsl/.codex-rsi-task-worker/slot-4/auth.json",
        "/home/nsl/.codex-rsi-task-worker/slot-5/auth.json",
        "/home/nsl/.codex-rsi-task-worker/slot-6/auth.json",
    ]
    assert command[command.index("--provider-config") + 1] == "/home/nsl/.codex-rsi-task-worker/api-provider.toml"


@pytest.mark.parametrize("delay", ["0", "-1", "nan", "301"])
def test_cli_rejects_restart_delays_that_could_spin_or_stall(delay: str) -> None:
    with pytest.raises(SystemExit):
        launcher._parser().parse_args(
            [
                "--repository",
                "OpenRSI-Foundation/RSI-Skills",
                "--auth-file",
                "/home/nsl/.codex/auth.json",
                "--archive-root",
                "/home/nsl/Yuetai/RSI_server/runner-runs",
                "--continuous",
                "--restart-delay",
                delay,
            ]
        )
