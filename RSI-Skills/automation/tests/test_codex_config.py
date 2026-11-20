from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

from automation.runner.codex_config import ConfigError, main, render_config


ROOT = Path(__file__).resolve().parents[2]
BASE_PATH = ROOT / "automation/codex-home/config.toml"
PROVIDER_EXAMPLE = ROOT / "runner/api-provider.example.toml"


def test_primary_config_is_identical_to_its_base() -> None:
    base = BASE_PATH.read_text(encoding="utf-8")

    assert render_config(base, None) == base


def test_api_config_preserves_search_and_both_permission_profiles() -> None:
    base = BASE_PATH.read_text(encoding="utf-8")
    provider = PROVIDER_EXAMPLE.read_text(encoding="utf-8")

    effective = tomllib.loads(render_config(base, provider))

    assert effective["model_provider"] == "rsi-api"
    assert effective["model_providers"]["rsi-api"]["wire_api"] == "responses"
    assert effective["model_providers"]["rsi-api"]["requires_openai_auth"] is True
    assert effective["web_search"] == "live"
    assert effective["permissions"]["rsi-workspace"]["network"]["enabled"] is True
    assert effective["permissions"]["rsi-workspace"]["filesystem"][
        "/run/rsi-codex"
    ] == "deny"
    assert effective["permissions"]["rsi-read-only"]["network"]["enabled"] is True
    assert effective["permissions"]["rsi-read-only"]["filesystem"][
        "/run/rsi-codex"
    ] == "deny"


def test_provider_config_rejects_unsupported_settings_instead_of_dropping_them() -> None:
    base = BASE_PATH.read_text(encoding="utf-8")
    unsupported = PROVIDER_EXAMPLE.read_text(encoding="utf-8") + (
        "api_key = 'must-not-be-here'\n"
    )

    with pytest.raises(ConfigError, match="unsupported provider setting: api_key"):
        render_config(base, unsupported)


def test_cli_reports_malformed_provider_without_printing_its_contents(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    secret_marker = "not-a-real-secret-marker"
    provider = tmp_path / "provider.toml"
    provider.write_text(
        f"model_provider = 'rsi-api'\nsecret = '{secret_marker}\n",
        encoding="utf-8",
    )
    output = tmp_path / "effective.toml"

    assert main(
        [
            "--base",
            str(BASE_PATH),
            "--provider-config",
            str(provider),
            "--output",
            str(output),
        ]
    ) == 1

    captured = capsys.readouterr()
    assert "provider configuration is invalid TOML" in captured.err
    assert secret_marker not in captured.err
    assert not output.exists()


def test_cli_fails_when_requested_provider_path_is_missing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    output = tmp_path / "effective.toml"

    assert main(
        [
            "--base",
            str(BASE_PATH),
            "--provider-config",
            str(tmp_path / "missing-provider.toml"),
            "--output",
            str(output),
        ]
    ) == 1

    assert "provider configuration was missing" in capsys.readouterr().err
    assert not output.exists()
