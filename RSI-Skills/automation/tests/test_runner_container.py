from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]
ENTRYPOINT = ROOT / "runner" / "entrypoint.sh"
DOCKERFILE = ROOT / "runner" / "Dockerfile"


def _fake_runner(tmp_path: Path) -> tuple[Path, Path]:
    arguments = tmp_path / "config-arguments"
    ran = tmp_path / "run-marker"
    config = tmp_path / "config.sh"
    config.write_text(
        "#!/bin/bash\n"
        "set -euo pipefail\n"
        "printf '%s\\n' \"$@\" > \"$RSI_TEST_ARGUMENTS\"\n"
        "exit \"${RSI_TEST_CONFIG_STATUS:-0}\"\n",
        encoding="utf-8",
    )
    run = tmp_path / "run.sh"
    run.write_text(
        "#!/bin/bash\n"
        "set -euo pipefail\n"
        "printf 'ran\\n' > \"$RSI_TEST_RUN_MARKER\"\n",
        encoding="utf-8",
    )
    config.chmod(0o755)
    run.chmod(0o755)
    return arguments, ran


def _environment(arguments: Path, ran: Path) -> dict[str, str]:
    return {
        **os.environ,
        "RSI_RUNNER_REPOSITORY_URL": "https://github.com/OpenRSI-Foundation/RSI-Skills",
        "RSI_RUNNER_NAME": "rsi-task-worker-host-123",
        "RSI_RUNNER_LABELS": "self-hosted,Linux,X64,rsi-task-worker",
        "RSI_TEST_ARGUMENTS": str(arguments),
        "RSI_TEST_RUN_MARKER": str(ran),
    }


def test_entrypoint_registers_once_with_stdin_token_and_runs(tmp_path: Path) -> None:
    arguments, ran = _fake_runner(tmp_path)

    result = subprocess.run(
        ["bash", str(ENTRYPOINT)],
        cwd=tmp_path,
        env=_environment(arguments, ran),
        input="short-lived-token\n",
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0
    assert arguments.read_text(encoding="utf-8").splitlines() == [
        "--unattended",
        "--ephemeral",
        "--replace",
        "--disableupdate",
        "--url",
        "https://github.com/OpenRSI-Foundation/RSI-Skills",
        "--token",
        "short-lived-token",
        "--name",
        "rsi-task-worker-host-123",
        "--labels",
        "self-hosted,Linux,X64,rsi-task-worker",
        "--work",
        "_work",
    ]
    assert ran.read_text(encoding="utf-8") == "ran\n"
    assert "short-lived-token" not in result.stdout
    assert "short-lived-token" not in result.stderr


@pytest.mark.parametrize("job", ["event", "intake", "proposal_handoff", "publisher", "reset", "notice"])
def test_control_entrypoint_accepts_exact_job_label_without_model_configuration(tmp_path, job):
    arguments, ran = _fake_runner(tmp_path)
    env = _environment(arguments, ran)
    env["RSI_RUNNER_LABELS"] = f"self-hosted,Linux,X64,rsi-x-control,rsi-control-run-123-2-{job}"
    result = subprocess.run(["bash", str(ENTRYPOINT)], cwd=tmp_path, env=env,
                            input="short-lived-token\n", capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert ran.exists() and env["RSI_RUNNER_LABELS"] in arguments.read_text()
    assert "short-lived-token" not in result.stdout + result.stderr


def test_entrypoint_accepts_the_supported_per_job_label_and_provider_mount(
    tmp_path: Path,
) -> None:
    arguments, ran = _fake_runner(tmp_path)
    environment = _environment(arguments, ran)
    environment["RSI_RUNNER_LABELS"] += ",rsi-task-run-12345-2"
    environment["RSI_CODEX_PROVIDER_CONFIG"] = "/run/rsi-codex/provider.toml"

    result = subprocess.run(
        ["bash", str(ENTRYPOINT)],
        cwd=tmp_path,
        env=environment,
        input="short-lived-token\n",
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    configured = arguments.read_text(encoding="utf-8").splitlines()
    assert configured[configured.index("--labels") + 1] == (
        "self-hosted,Linux,X64,rsi-task-worker,rsi-task-run-12345-2"
    )
    assert ran.read_text(encoding="utf-8") == "ran\n"


@pytest.mark.parametrize(
    "labels",
    [
        "self-hosted,Linux,X64,rsi-task-worker,rsi-task-run-0-1",
        "self-hosted,Linux,X64,rsi-task-worker,unexpected",
        "self-hosted,Linux,X64,rsi-task-worker,rsi-task-run-1-1,extra",
    ],
)
def test_entrypoint_rejects_unsupported_extra_labels(
    tmp_path: Path, labels: str
) -> None:
    arguments, ran = _fake_runner(tmp_path)
    environment = _environment(arguments, ran)
    environment["RSI_RUNNER_LABELS"] = labels

    result = subprocess.run(
        ["bash", str(ENTRYPOINT)],
        cwd=tmp_path,
        env=environment,
        input="short-lived-token\n",
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode != 0
    assert not arguments.exists()
    assert not ran.exists()


def test_entrypoint_stops_when_registration_fails(tmp_path: Path) -> None:
    arguments, ran = _fake_runner(tmp_path)
    environment = _environment(arguments, ran)
    environment["RSI_TEST_CONFIG_STATUS"] = "23"

    result = subprocess.run(
        ["bash", str(ENTRYPOINT)],
        cwd=tmp_path,
        env=environment,
        input="short-lived-token\n",
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 23
    assert not ran.exists()
    assert "short-lived-token" not in result.stdout
    assert "short-lived-token" not in result.stderr


def test_entrypoint_requires_bounded_runtime_values(tmp_path: Path) -> None:
    arguments, ran = _fake_runner(tmp_path)
    environment = _environment(arguments, ran)
    del environment["RSI_RUNNER_LABELS"]

    result = subprocess.run(
        ["bash", str(ENTRYPOINT)],
        cwd=tmp_path,
        env=environment,
        input="short-lived-token\n",
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode != 0
    assert not arguments.exists()
    assert not ran.exists()
    assert "short-lived-token" not in result.stdout
    assert "short-lived-token" not in result.stderr


def test_runner_image_pins_node_and_codex_for_chatgpt_execution() -> None:
    dockerfile = DOCKERFILE.read_text(encoding="utf-8")

    assert "ARG NODE_VERSION=24.19.0" in dockerfile
    assert (
        "ARG NODE_SHA256="
        "14b342e71204f811bde6153be8e04b62aef63c236fef92b55f9c83154b409647"
    ) in dockerfile
    assert "ARG CODEX_VERSION=0.156.0" in dockerfile
    assert '"@openai/codex@${CODEX_VERSION}"' in dockerfile
    assert "chmod 4755 /usr/bin/bwrap" in dockerfile


@pytest.mark.skipif(
    os.environ.get("RSI_RUNNER_IMAGE_TEST") != "1",
    reason="requires the locally built runner image and Docker daemon",
)
def test_built_runner_image_provides_workflow_command_line_tools() -> None:
    result = subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "--entrypoint",
            "/bin/bash",
            "rsi-task-worker:2.337.0",
            "-lc",
            (
                "command -v gh && command -v git && command -v python3 "
                "&& command -v sudo && command -v bwrap && command -v node "
                "&& command -v codex && gh --version "
                "&& test \"$(node --version)\" = v24.19.0 "
                "&& test \"$(codex --version)\" = 'codex-cli 0.156.0'"
            ),
        ],
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stdout + result.stderr
