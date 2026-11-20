from __future__ import annotations

import json
import os
from dataclasses import replace
from io import StringIO
from pathlib import Path
from typing import Mapping

import pytest

import automation.runner.codex_chatgpt as codex_chatgpt_module
from automation.runner.codex_chatgpt import (
    CodexSettings,
    _check_file_as_user,
    actor_is_allowed,
    build_codex_command,
    parse_extra_args,
    validate_settings,
)


def _settings(tmp_path: Path) -> CodexSettings:
    workspace = tmp_path / "agent-workspace"
    prompt = tmp_path / "trusted" / "prompts" / "assumptions.md"
    schema = tmp_path / "trusted" / "schemas" / "assumptions.schema.json"
    output = workspace / "slots" / "assumptions" / "result.json"
    home = tmp_path / "codex-home"
    for path in (workspace, prompt.parent, schema.parent, output.parent, home):
        path.mkdir(parents=True, exist_ok=True)
    prompt.write_text("Review the task.\n", encoding="utf-8")
    schema.write_text(json.dumps({"type": "object"}), encoding="utf-8")
    output.write_text("", encoding="utf-8")
    return CodexSettings(
        working_directory=workspace,
        permission_profile="rsi-workspace",
        prompt_file=prompt,
        output_file=output,
        output_schema_file=schema,
        model="gpt-5.6-sol",
        effort="high",
        codex_home=home,
        extra_args=(),
        codex_user="rsi-codex",
    )


@pytest.mark.parametrize(
    ("model", "effort"),
    [("gpt-6-astra", "xhigh"), ("gpt-6-sol", "xhigh"), ("gpt-5.6-sol", "high")],
)
def test_build_codex_command_uses_chatgpt_home_and_unprivileged_user(
    tmp_path: Path, model: str, effort: str,
) -> None:
    settings = replace(_settings(tmp_path), model=model, effort=effort)

    command = build_codex_command(settings, codex_path=Path("/usr/local/bin/codex"))

    assert command.count("--json") == 1
    assert [argument for argument in command if argument != "--json"] == [
        "/usr/bin/sudo",
        "-u",
        "rsi-codex",
        "--",
        "/usr/bin/env",
        f"CODEX_HOME={settings.codex_home}",
        "CODEX_INTERNAL_ORIGINATOR_OVERRIDE=codex_github_action",
        "/usr/local/bin/codex",
        "exec",
        "--skip-git-repo-check",
        "--cd",
        str(settings.working_directory),
        "--output-last-message",
        str(settings.output_file),
        "--output-schema",
        str(settings.output_schema_file),
        "--model",
        model,
        "--config",
        f'model_reasoning_effort="{effort}"',
        "--config",
        'default_permissions="rsi-workspace"',
    ]


def test_extra_args_preserve_resumable_sessions_and_fixed_permissions() -> None:
    assert parse_extra_args("[]") == ()
    for arguments in (
        '["--ephemeral"]',
        '["--dangerously-bypass-approvals-and-sandbox"]',
        '["--model", "different-model"]',
    ):
        with pytest.raises(ValueError):
            parse_extra_args(arguments)
    with pytest.raises(ValueError, match="JSON array"):
        parse_extra_args("--ephemeral")


def test_private_output_slot_is_checked_as_the_codex_user(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[list[str]] = []

    def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(command)
        return subprocess.CompletedProcess(command, 0)

    import subprocess

    monkeypatch.setattr("automation.runner.codex_chatgpt.subprocess.run", fake_run)
    output = tmp_path / "private" / "result.json"

    _check_file_as_user(output, "rsi-codex", nonempty=True)

    assert calls == [
        [
            "/usr/bin/sudo",
            "-u",
            "rsi-codex",
            "--",
            "/usr/bin/test",
            "!",
            "-L",
            str(output),
        ],
        [
            "/usr/bin/sudo",
            "-u",
            "rsi-codex",
            "--",
            "/usr/bin/test",
            "-f",
            str(output),
        ],
        [
            "/usr/bin/sudo",
            "-u",
            "rsi-codex",
            "--",
            "/usr/bin/test",
            "-s",
            str(output),
        ],
    ]


@pytest.mark.parametrize(
    ("actor", "permission", "users", "bots", "expected"),
    [
        ("maintainer", "admin", (), (), True),
        ("author", "none", ("author",), (), True),
        ("rsi-index-task-dispatcher[bot]", "none", (), ("rsi-index-task-dispatcher[bot]",), True),
        ("outsider", "read", ("author",), ("trusted[bot]",), False),
    ],
)
def test_actor_gate_preserves_action_authorization(
    actor: str,
    permission: str,
    users: tuple[str, ...],
    bots: tuple[str, ...],
    expected: bool,
) -> None:
    assert actor_is_allowed(actor, permission, users, bots) is expected


def _isolated_validation_settings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[CodexSettings, Path, Path]:
    workspace = tmp_path / "workspace"
    working = workspace / "agent-workspace"
    prompt = workspace / "trusted/skills/automation/prompts/assumptions.md"
    schema_root = working / ".schemas"
    schema = schema_root / "assumptions.schema.json"
    output = working / "slots/assumptions/result.json"
    runner_temp = tmp_path / "runner-temp"
    home = runner_temp / "rsi-codex-homes/assumptions"
    for path in (working, prompt.parent, schema_root, output.parent, home):
        path.mkdir(parents=True, exist_ok=True)
    prompt.write_text("Review the task.\n", encoding="utf-8")
    for name in (
        "assumptions.schema.json",
        "generation.schema.json",
        "review.schema.json",
    ):
        target = schema_root / name
        target.write_text(json.dumps({"type": "object"}), encoding="utf-8")
        target.chmod(0o444)
    schema_root.chmod(0o555)
    output.write_text("", encoding="utf-8")
    auth = tmp_path / "auth.json"
    auth.write_text("{}\n", encoding="utf-8")
    auth.chmod(0o600)
    (home / "auth.json").symlink_to(auth)
    monkeypatch.setattr(codex_chatgpt_module, "_AUTH_TARGET", auth)
    monkeypatch.setattr(
        codex_chatgpt_module,
        "_check_file_as_user",
        lambda *_args, **_kwargs: None,
    )
    return (
        CodexSettings(
            working_directory=working,
            permission_profile="rsi-workspace",
            prompt_file=prompt,
            output_file=output,
            output_schema_file=schema,
            model="gpt-5.6-sol",
            effort="high",
            codex_home=home,
            extra_args=(),
            codex_user="rsi-codex",
        ),
        workspace,
        runner_temp,
    )


def test_settings_require_the_exact_staged_schema_root(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings, workspace, runner_temp = _isolated_validation_settings(
        tmp_path, monkeypatch
    )

    try:
        validate_settings(
            settings,
            github_workspace=workspace,
            runner_temp=runner_temp,
        )

        trusted_schema = workspace / "trusted/skills/automation/schemas/openai/assumptions.schema.json"
        trusted_schema.parent.mkdir(parents=True)
        trusted_schema.write_text("{}\n", encoding="utf-8")
        with pytest.raises(ValueError, match="trusted root"):
            validate_settings(
                replace(settings, output_schema_file=trusted_schema),
                github_workspace=workspace,
                runner_temp=runner_temp,
            )
    finally:
        settings.output_schema_file.parent.chmod(0o755)


@pytest.mark.parametrize(
    "mutation",
    ("symlink", "hardlink", "extra", "alias"),
)
def test_settings_reject_unsafe_or_nonexact_staged_schema_trees(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mutation: str,
) -> None:
    settings, workspace, runner_temp = _isolated_validation_settings(
        tmp_path, monkeypatch
    )
    schema_root = settings.output_schema_file.parent
    selected = settings.output_schema_file
    schema_root.chmod(0o755)
    if mutation == "symlink":
        selected.unlink()
        selected.symlink_to(schema_root / "generation.schema.json")
    elif mutation == "hardlink":
        selected.unlink()
        os.link(schema_root / "generation.schema.json", selected)
    elif mutation == "extra":
        (schema_root / "extra.schema.json").write_text("{}\n", encoding="utf-8")
    else:
        alias = schema_root / "Assumptions.schema.json"
        alias.write_text("{}\n", encoding="utf-8")
        settings = replace(settings, output_schema_file=alias)
    schema_root.chmod(0o555)

    try:
        with pytest.raises(ValueError, match="output schema"):
            validate_settings(
                settings,
                github_workspace=workspace,
                runner_temp=runner_temp,
            )
    finally:
        schema_root.chmod(0o755)


def test_settings_reject_a_symlinked_trusted_prompt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings, workspace, runner_temp = _isolated_validation_settings(
        tmp_path, monkeypatch
    )
    replacement = settings.prompt_file.with_name("generate.md")
    replacement.write_text("Generate the task.\n", encoding="utf-8")
    settings.prompt_file.unlink()
    settings.prompt_file.symlink_to(replacement)

    try:
        with pytest.raises(ValueError, match="prompt"):
            validate_settings(
                settings,
                github_workspace=workspace,
                runner_temp=runner_temp,
            )
    finally:
        settings.output_schema_file.parent.chmod(0o755)


_CAPACITY_ERROR = "Selected model is at capacity. Please try a different model."
_SESSION_ID = "0199a213-81c0-7800-8aa1-bbab2a035a53"


def _mock_capacity_attempts(
    monkeypatch: pytest.MonkeyPatch,
    outcomes: list[tuple[int, str | None, str]],
) -> tuple[
    list[tuple[list[str], str, dict[str, str]]],
    list[float],
    list[CodexSettings],
]:
    calls: list[tuple[list[str], str, dict[str, str]]] = []
    delays: list[float] = []
    prepared: list[CodexSettings] = []
    clock = [0.0]

    def fake_attempt(
        command: list[str], prompt: str, environment: Mapping[str, str],
    ) -> codex_chatgpt_module.AttemptResult:
        calls.append((command, prompt, dict(environment)))
        assert outcomes, "unexpected extra Codex attempt"
        return codex_chatgpt_module.AttemptResult(*outcomes.pop(0))

    def fake_sleep(delay: float) -> None:
        assert delay > 0
        delays.append(delay)
        clock[0] += delay

    def fake_prepare(
        settings: CodexSettings, environment: Mapping[str, str],
    ) -> None:
        prepared.append(settings)

    monkeypatch.setattr(codex_chatgpt_module, "_run_attempt", fake_attempt)
    monkeypatch.setattr(codex_chatgpt_module, "_prepare_capacity_retry", fake_prepare)
    monkeypatch.setattr(codex_chatgpt_module.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(codex_chatgpt_module.time, "sleep", fake_sleep)
    return calls, delays, prepared


@pytest.mark.parametrize(
    "capacity_error",
    [_CAPACITY_ERROR, f"stream disconnected before completion: {_CAPACITY_ERROR}"],
)
def test_capacity_retry_resumes_exact_session_and_preserves_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capacity_error: str,
) -> None:
    settings = _settings(tmp_path)
    generated = settings.working_directory / "output" / "task.py"
    generated.parent.mkdir()
    generated.write_text("partially completed task\n", encoding="utf-8")
    environment = {"PATH": "/usr/local/bin:/usr/bin:/bin"}
    calls, delays, prepared = _mock_capacity_attempts(
        monkeypatch,
        [(1, _SESSION_ID, capacity_error), (0, _SESSION_ID, "")],
    )

    result = codex_chatgpt_module.run_with_capacity_retry(
        settings, "Generate the task.", environment,
    )

    assert result == 0
    assert len(calls) == 2
    assert calls[0][0] == build_codex_command(settings)
    assert calls[1][0] == [*calls[0][0], "resume", _SESSION_ID, "-"]
    assert calls[0][1] == "Generate the task."
    assert calls[1][1] == codex_chatgpt_module._CAPACITY_RESUME_PROMPT
    assert calls[0][2] == calls[1][2] == environment
    assert delays == [30]
    assert prepared == [settings]
    assert generated.read_text(encoding="utf-8") == "partially completed task\n"


def test_capacity_before_session_retries_original_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _settings(tmp_path)
    calls, delays, prepared = _mock_capacity_attempts(
        monkeypatch,
        [(1, None, _CAPACITY_ERROR), (0, _SESSION_ID, "")],
    )

    assert codex_chatgpt_module.run_with_capacity_retry(
        settings, "Original task instructions.", {},
    ) == 0

    assert calls[0] == calls[1]
    assert "resume" not in calls[1][0]
    assert delays == [30]
    assert prepared == [settings]


def test_capacity_retry_retains_session_when_next_failure_omits_thread_event(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _settings(tmp_path)
    calls, delays, prepared = _mock_capacity_attempts(
        monkeypatch,
        [
            (1, _SESSION_ID, _CAPACITY_ERROR),
            (1, None, _CAPACITY_ERROR),
            (0, _SESSION_ID, ""),
        ],
    )

    assert codex_chatgpt_module.run_with_capacity_retry(settings, "Task", {}) == 0

    assert calls[1] == calls[2]
    assert calls[2][0][-3:] == ["resume", _SESSION_ID, "-"]
    assert delays == [30, 60]
    assert prepared == [settings, settings]


@pytest.mark.parametrize(
    ("returncode", "error"),
    [
        (0, ""),
        (0, _CAPACITY_ERROR),
        (1, "Authentication failed"),
        (1, "You have hit your usage limit"),
        (1, ""),
        (-15, _CAPACITY_ERROR),
        (130, _CAPACITY_ERROR),
        (137, _CAPACITY_ERROR),
        (143, _CAPACITY_ERROR),
    ],
)
def test_noncapacity_errors_signals_and_success_do_not_retry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    returncode: int,
    error: str,
) -> None:
    settings = _settings(tmp_path)
    calls, delays, prepared = _mock_capacity_attempts(
        monkeypatch, [(returncode, _SESSION_ID, error)],
    )

    result = codex_chatgpt_module.run_with_capacity_retry(settings, "Task", {})

    assert result == returncode
    assert len(calls) == 1
    assert delays == []
    assert prepared == []


def test_capacity_retry_stops_if_error_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _settings(tmp_path)
    calls, delays, prepared = _mock_capacity_attempts(
        monkeypatch,
        [(1, _SESSION_ID, _CAPACITY_ERROR), (1, _SESSION_ID, "Authentication failed")],
    )

    assert codex_chatgpt_module.run_with_capacity_retry(settings, "Task", {}) == 1

    assert len(calls) == 2
    assert delays == [30]
    assert prepared == [settings]


def test_capacity_retry_deadline_stops_with_diagnostic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _settings(tmp_path)
    calls, delays, prepared = _mock_capacity_attempts(
        monkeypatch, [(1, _SESSION_ID, _CAPACITY_ERROR)] * 10,
    )
    monkeypatch.setattr(codex_chatgpt_module, "_CAPACITY_RETRY_WINDOW_SECONDS", 120)

    with pytest.raises(RuntimeError, match="capacity") as failure:
        codex_chatgpt_module.run_with_capacity_retry(settings, "Task", {})

    assert 1 < len(calls) <= 3
    assert sum(delays) <= 120
    assert len(prepared) == len(calls) - 1
    assert "2-minute" in str(failure.value)


@pytest.mark.parametrize("needs_kill", [False, True])
@pytest.mark.parametrize("hardlinked_result", [False, True])
def test_retry_cleanup_stops_tools_before_clearing_only_result_slot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    needs_kill: bool,
    hardlinked_result: bool,
) -> None:
    import subprocess

    settings = _settings(tmp_path)
    generated = settings.working_directory / "task.py"
    generated.write_text("keep completed work\n", encoding="utf-8")
    if hardlinked_result:
        settings.output_file.unlink()
        os.link(generated, settings.output_file)
    else:
        settings.output_file.write_text("stale result", encoding="utf-8")
    commands: list[list[str]] = []
    stopped = False
    checked = False
    real_run = subprocess.run

    def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        nonlocal stopped
        commands.append(command)
        if "/usr/bin/pkill" in command:
            stopped = "-KILL" in command or not needs_kill
            return subprocess.CompletedProcess(command, 0)
        if command[0] == "/usr/bin/pgrep":
            return subprocess.CompletedProcess(command, 1 if stopped else 0)
        assert stopped and checked
        assert command[:6] == [
            "/usr/bin/sudo", "-u", settings.codex_user, "--", "/usr/bin/python3", "-c",
        ]
        assert command[-1] == str(settings.output_file)
        # Execute only the trusted file-slot helper against pytest's temporary
        # files; no sudo, user processes, credentials, or model calls are used.
        return real_run(command[4:], **kwargs)

    def fake_check(path: Path, user: str) -> None:
        nonlocal checked
        assert stopped
        assert path == settings.output_file
        assert user == settings.codex_user
        checked = True

    monkeypatch.setattr(codex_chatgpt_module.subprocess, "run", fake_run)
    monkeypatch.setattr(codex_chatgpt_module, "_check_file_as_user", fake_check)
    monkeypatch.setattr(codex_chatgpt_module.time, "sleep", lambda _seconds: None)

    codex_chatgpt_module._prepare_capacity_retry(settings, {})

    assert commands[0] == [
        "/usr/bin/sudo", "/usr/bin/pkill", "-TERM", "-u", settings.codex_user,
    ]
    assert any("-KILL" in command for command in commands) is needs_kill
    assert settings.output_file.read_text(encoding="utf-8") == ""
    assert settings.output_file.stat().st_nlink == 1
    assert settings.output_file.stat().st_mode & 0o777 == 0o600
    assert settings.output_file.stat().st_ino != generated.stat().st_ino
    assert generated.read_text(encoding="utf-8") == "keep completed work\n"


def test_retry_cleanup_failure_stops_before_touching_result_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import subprocess

    settings = _settings(tmp_path)
    settings.output_file.write_text("keep for diagnosis", encoding="utf-8")
    commands: list[list[str]] = []

    def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        commands.append(command)
        return subprocess.CompletedProcess(command, 2)

    monkeypatch.setattr(codex_chatgpt_module.subprocess, "run", fake_run)

    with pytest.raises(RuntimeError, match="stop previous Codex tools"):
        codex_chatgpt_module._prepare_capacity_retry(settings, {})

    assert len(commands) == 1
    assert settings.output_file.read_text(encoding="utf-8") == "keep for diagnosis"


def test_capacity_failure_records_phase_and_error_for_workflow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _settings(tmp_path)
    controller_root = tmp_path / "controller"
    monkeypatch.setenv("RSI_CONTROLLER_ROOT", str(controller_root))
    diagnostic = f"{_CAPACITY_ERROR} Automatic retries exhausted the 30-minute window."

    codex_chatgpt_module._record_failure(settings, RuntimeError(diagnostic))

    recorded = json.loads((controller_root / "workflow-error.json").read_text())
    assert recorded == {
        "command": "codex.assumptions",
        "details": f"Codex phase assumptions: {diagnostic}",
    }


class _RecordedInput(StringIO):
    value = ""

    def close(self) -> None:
        self.value = self.getvalue()
        super().close()


@pytest.mark.parametrize(
    ("events", "returncode", "expected_error"),
    [
        ([{"type": "turn.failed", "error": {"message": _CAPACITY_ERROR}}], 1, _CAPACITY_ERROR),
        ([{"type": "error", "message": _CAPACITY_ERROR}], 1, _CAPACITY_ERROR),
        (
            [
                {"type": "item.completed", "item": {"type": "agent_message", "text": _CAPACITY_ERROR}},
                {"type": "item.completed", "item": {"type": "command_execution", "aggregated_output": _CAPACITY_ERROR}},
            ],
            1,
            "",
        ),
        (
            [
                {"type": "error", "message": _CAPACITY_ERROR},
                {"type": "turn.completed", "usage": {}},
            ],
            0,
            "",
        ),
        (
            [
                {"type": "error", "message": _CAPACITY_ERROR},
                {"type": "turn.failed", "error": {"message": "Authentication failed"}},
            ],
            1,
            "Authentication failed",
        ),
    ],
)
def test_attempt_classifies_only_terminal_provider_events_and_streams_output(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    events: list[dict[str, object]],
    returncode: int,
    expected_error: str,
) -> None:
    import subprocess

    event_stream = "\n".join(
        json.dumps(event)
        for event in [{"type": "thread.started", "thread_id": _SESSION_ID}, *events]
    ) + "\n"
    command = ["codex", "exec", "--json"]
    environment = {"PATH": "/usr/bin"}

    class FakeProcess:
        def __init__(self) -> None:
            self.stdin = _RecordedInput()
            self.stdout = StringIO(event_stream)
            self.returncode = returncode

        def __enter__(self) -> FakeProcess:
            return self

        def __exit__(self, *_args: object) -> None:
            pass

        def wait(self) -> int:
            # Progress must already have reached the caller before process exit.
            assert event_stream in capsys.readouterr().out
            return self.returncode

    process = FakeProcess()

    def fake_popen(arguments: list[str], **kwargs: object) -> FakeProcess:
        assert arguments == command
        assert kwargs["stdin"] == subprocess.PIPE
        assert kwargs["stdout"] == subprocess.PIPE
        assert kwargs.get("stderr") is None
        assert kwargs["env"] == environment
        return process

    monkeypatch.setattr(codex_chatgpt_module.subprocess, "Popen", fake_popen)

    result = codex_chatgpt_module._run_attempt(command, "Do the task.", environment)

    assert result.returncode == returncode
    assert result.session_id == _SESSION_ID
    assert result.error == expected_error
    assert process.stdin.value == "Do the task."
