from __future__ import annotations

import argparse
import json
import sys
import tomllib
from pathlib import Path


class ConfigError(ValueError):
    """A Codex configuration could not be safely composed."""


def render_config(base: str, provider: str | None) -> str:
    base_config = _parse_toml(base, "base Codex configuration")
    if provider is None:
        return base
    if "model_provider" in base_config or "model_providers" in base_config:
        raise ConfigError("base Codex configuration already selects a provider")

    provider_config = _parse_toml(provider, "provider configuration")
    supported_top_level = {"model_provider", "model_providers"}
    unsupported_top_level = sorted(set(provider_config) - supported_top_level)
    if unsupported_top_level:
        raise ConfigError(
            f"unsupported provider setting: {unsupported_top_level[0]}"
        )
    if set(provider_config) != supported_top_level:
        raise ConfigError(
            "provider configuration must define model_provider and model_providers"
        )
    if provider_config["model_provider"] != "rsi-api":
        raise ConfigError("provider configuration must select rsi-api")

    providers = provider_config["model_providers"]
    if not isinstance(providers, dict) or set(providers) != {"rsi-api"}:
        raise ConfigError(
            "provider configuration must define only model_providers.rsi-api"
        )
    settings = providers["rsi-api"]
    if not isinstance(settings, dict):
        raise ConfigError("model_providers.rsi-api must be a table")
    supported_provider = {
        "name",
        "base_url",
        "wire_api",
        "requires_openai_auth",
    }
    unsupported_provider = sorted(set(settings) - supported_provider)
    if unsupported_provider:
        raise ConfigError(
            f"unsupported provider setting: {unsupported_provider[0]}"
        )
    if set(settings) != supported_provider:
        missing = sorted(supported_provider - set(settings))
        raise ConfigError(f"provider configuration is missing setting: {missing[0]}")
    if not isinstance(settings["name"], str) or not settings["name"]:
        raise ConfigError("provider name must be a non-empty string")
    if not isinstance(settings["base_url"], str) or not settings["base_url"]:
        raise ConfigError("provider base_url must be a non-empty string")
    if settings["wire_api"] != "responses":
        raise ConfigError("provider wire_api must be responses")
    if settings["requires_openai_auth"] is not True:
        raise ConfigError("provider requires_openai_auth must be true")

    rendered = (
        'model_provider = "rsi-api"\n\n'
        + base.rstrip()
        + "\n\n[model_providers.rsi-api]\n"
        + f"name = {json.dumps(settings['name'])}\n"
        + f"base_url = {json.dumps(settings['base_url'])}\n"
        + 'wire_api = "responses"\n'
        + "requires_openai_auth = true\n"
    )
    _parse_toml(rendered, "effective Codex configuration")
    return rendered


def _parse_toml(value: str, description: str) -> dict[str, object]:
    try:
        parsed = tomllib.loads(value)
    except tomllib.TOMLDecodeError:
        raise ConfigError(f"{description} is invalid TOML") from None
    return parsed


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Compose a bounded Codex provider overlay onto the base policy."
    )
    parser.add_argument("--base", required=True, type=Path)
    parser.add_argument("--provider-config", type=Path)
    parser.add_argument("--output", required=True, type=Path)
    return parser


def main(argv: list[str] | None = None) -> int:
    arguments = _parser().parse_args(argv)
    try:
        try:
            base = arguments.base.read_text(encoding="utf-8")
        except FileNotFoundError:
            raise ConfigError("base Codex configuration was missing") from None
        provider = None
        if arguments.provider_config is not None:
            try:
                provider = arguments.provider_config.read_text(encoding="utf-8")
            except FileNotFoundError:
                raise ConfigError("provider configuration was missing") from None
        arguments.output.write_text(
            render_config(base, provider), encoding="utf-8"
        )
        return 0
    except (ConfigError, OSError) as error:
        print(f"Codex configuration error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
