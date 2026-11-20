"""Codex behind the gateway on the harness's cluster path (bundled RSI-Harness).

Run from the task root: ``python -m pytest setup/tests/test_codex_system_config.py``
with an interpreter that can import the bundled harness (its own environment,
``uv sync`` in ``RSI-Harness``); elsewhere every test is skipped.

The cluster path never runs the Docker ``install_cmds`` that write a Codex
model provider. The bundled harness (ede1e7c) names the provider at launch,
``-c model_provider=rsi_proxy`` with that provider's name, base_url, env_key
and wire_api, and the operator gives the provider's other settings (retries,
stream idle timeout, transport) in a read only system config file bound at
``/etc/codex/config.toml`` through ``apptainer.work_binds``, under the same
provider name (``setup/operator/README.md``, "Codex behind the gateway";
``setup/operator/codex-system-config.example.toml``). These tests pin the
runtime properties of the bundled harness that this mechanism relies on.
The harness itself stays byte equal to its pinned commit. The launch and
template tests need only the harness's agent modules; the bind tests need
its cluster runtime, which imports on macOS too since harness b30cbe3
(before, they were skipped there), with the Work isolation check stubbed.
"""

from __future__ import annotations

import copy
import importlib.util
import shlex
import sys
import tomllib
from itertools import pairwise
from pathlib import Path, PurePosixPath
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
HARNESS = ROOT.parent / "RSI-Harness"
HARNESS_SRC = HARNESS / "src"

SYSTEM_CONFIG = PurePosixPath("/etc/codex/config.toml")
TEMPLATE = ROOT / "setup" / "operator" / "codex-system-config.example.toml"
PROVIDER = "rsi_proxy"
# What the gateway's Codex arm needs of the provider beyond the launch flags.
GATEWAY_SETTINGS = {"request_max_retries": 100, "stream_max_retries": 100, "stream_idle_timeout_ms": 1800000,
                    "supports_websockets": False}
GATEWAY = "https://gateway.example/agent"
WORK_TOKEN = "per-run-work-token"


@pytest.fixture(scope="module")
def h():
    """The bundled harness modules this file uses, or a skip."""
    if str(HARNESS_SRC) not in sys.path:
        sys.path.insert(0, str(HARNESS_SRC))
    try:
        from rsi_harness.cluster.bluevela import runtime
        from rsi_harness.cluster.config import ApptainerBindProfile, load_cluster_profile
        from rsi_harness.integrations.rsi_loop import RSILoopAgentAdapter
        from rsi_harness.models import AgentHookRequest, AgentPrepareRequest, AgentRunResult
        from rsi_loop.harness.config import RSILoopConfig
    except Exception as error:  # noqa: BLE001
        pytest.skip(f"the bundled harness is not importable here: {error}")
    # The harness's own test factory, loaded by path: the task root has a tests directory of its own.
    spec = importlib.util.spec_from_file_location("d153_bundled_harness_factories", HARNESS / "tests" / "factories.py")
    factories = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(factories)
    return SimpleNamespace(
        runtime=runtime, ApptainerBindProfile=ApptainerBindProfile, load_cluster_profile=load_cluster_profile,
        RSILoopAgentAdapter=RSILoopAgentAdapter, AgentHookRequest=AgentHookRequest,
        AgentPrepareRequest=AgentPrepareRequest, AgentRunResult=AgentRunResult, RSILoopConfig=RSILoopConfig,
        make_run_plan=factories.make_run_plan,
    )


@pytest.fixture(scope="module")
def loop():
    """The bundled harness's agent layer (no cluster runtime), or a skip."""
    if str(HARNESS_SRC) not in sys.path:
        sys.path.insert(0, str(HARNESS_SRC))
    try:
        from rsi_harness.integrations.rsi_loop import RSILoopAgentAdapter
        from rsi_harness.models import AgentPrepareRequest
        from rsi_loop.harness.agent import codex
        from rsi_loop.harness.config import RSILoopConfig
    except Exception as error:  # noqa: BLE001
        pytest.skip(f"the bundled harness agent layer is not importable here: {error}")
    spec = importlib.util.spec_from_file_location("d153_bundled_harness_factories_l", HARNESS / "tests" / "factories.py")
    factories = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(factories)
    return SimpleNamespace(RSILoopAgentAdapter=RSILoopAgentAdapter, AgentPrepareRequest=AgentPrepareRequest,
                           RSILoopConfig=RSILoopConfig, codex=codex, make_run_plan=factories.make_run_plan)


def _launch_overrides(command: str) -> dict[str, str]:
    """The ``-c key=value`` overrides of the launch line of a Codex command (the shell words, quotes removed)."""
    launch = command.rpartition("\n")[2]
    words = shlex.split(launch.replace('"$OPENAI_BASE_URL"', "OPENAI_BASE_URL_VALUE"))
    return dict(value.split("=", 1) for option, value in pairwise(words) if option == "-c")


def _apply(config: dict, overrides: dict[str, str]) -> dict:
    """Codex's ``-c`` semantics as documented: a dotted path sets that one
    nested value (parsed as TOML, else a string) over the merged config files."""
    out = copy.deepcopy(config)
    for key, raw in overrides.items():
        try:
            value = tomllib.loads(f"v = {raw}")["v"]
        except tomllib.TOMLDecodeError:
            value = raw
        node = out
        *parents, leaf = key.split(".")
        for part in parents:
            node = node.setdefault(part, {})
        node[leaf] = value
    return out


def test_codex_launch_names_the_rsi_proxy_provider(loop):
    """Harness b30cbe3: with an agent base URL every Codex launch names the
    provider rsi_proxy and sets only its name, base_url, env_key and
    wire_api; without one it names none."""
    agent = loop.codex.CodexAgent(loop.RSILoopConfig(agent_api_key=WORK_TOKEN, agent_api_base_url=GATEWAY))
    overrides = _launch_overrides(agent.format_run_cmd("/tmp/p.md", model="gpt-test"))
    provider = {k: v for k, v in overrides.items() if k.startswith(("model_provider", "model_providers."))}
    assert provider == {
        "model_provider": PROVIDER,
        f"model_providers.{PROVIDER}.name": PROVIDER,
        f"model_providers.{PROVIDER}.base_url": '"OPENAI_BASE_URL_VALUE"',
        f"model_providers.{PROVIDER}.env_key": "OPENAI_API_KEY",
        f"model_providers.{PROVIDER}.wire_api": "responses",
    }
    for resume in (False, True):
        assert _launch_overrides(agent.format_run_cmd("/tmp/p.md", resume=resume))["model_provider"] == PROVIDER
    bare = loop.codex.CodexAgent(loop.RSILoopConfig(agent_api_key=WORK_TOKEN))
    assert not any(k.startswith("model_provider") for k in _launch_overrides(bare.format_run_cmd("/tmp/p.md")))


def test_codex_system_config_template_keeps_the_gateway_settings(loop):
    """The operator's system config names the same provider, so the launch
    flags replace four keys and the gateway settings stay (INFERRED for Codex
    0.162.1: its documented -c semantics, modeled by _apply)."""
    template = tomllib.loads(TEMPLATE.read_text())
    assert template["model_provider"] == PROVIDER and list(template["model_providers"]) == [PROVIDER]
    table = template["model_providers"][PROVIDER]
    assert {k: table[k] for k in GATEWAY_SETTINGS} == GATEWAY_SETTINGS
    assert table["base_url"] == "https://<gateway>/agent"
    agent = loop.codex.CodexAgent(loop.RSILoopConfig(agent_api_key=WORK_TOKEN, agent_api_base_url=GATEWAY))
    overrides = _launch_overrides(agent.format_run_cmd("/tmp/p.md", model="gpt-test"))
    effective = _apply(template, overrides)
    used = effective["model_providers"][effective["model_provider"]]
    assert {k: used[k] for k in GATEWAY_SETTINGS} == GATEWAY_SETTINGS
    assert used["base_url"] == "OPENAI_BASE_URL_VALUE"
    # The template's own launch keys equal the launch's, so either layer gives the same provider identity.
    assert {k: table[k] for k in ("name", "env_key", "wire_api")} == \
        {k: used[k] for k in ("name", "env_key", "wire_api")}
    # A provider of another name (the earlier arms' layout) loses its settings to the launch flags.
    other = {"model_provider": "gateway", "model_providers": {"gateway": dict(table, name="gateway")}}
    lost = _apply(other, overrides)
    assert lost["model_provider"] == PROVIDER and "request_max_retries" not in lost["model_providers"][PROVIDER]


def _no_network_codex_plan(h, tmp_path: Path):
    plan = h.make_run_plan(tmp_path)
    agent = plan.task.agent.model_copy(update={
        "model": "gpt-test",
        "reasoning_effort": "xhigh",
        "network": plan.task.agent.network.model_copy(update={"mode": "no-network"}),
    })
    return plan.model_copy(update={"task": plan.task.model_copy(update={"agent": agent})})


def _config(h):
    return h.RSILoopConfig(agent_api_key=WORK_TOKEN, agent_api_base_url=GATEWAY)


def _runtime_with_system_config(h, tmp_path: Path, monkeypatch):
    node_tmp = tmp_path / "node-tmp"
    node_tmp.mkdir()
    monkeypatch.setenv("RSI_HARNESS_NODE_TMP", str(node_tmp))
    system_config = tmp_path / "codex-system-config.toml"
    system_config.write_text('model_provider = "gateway"\n')
    profile = h.load_cluster_profile("bluevela")
    assert profile.apptainer.mount_policy == "scoped"
    binds = (*profile.apptainer.work_binds, h.ApptainerBindProfile(source=system_config, target=SYSTEM_CONFIG))
    profile = profile.model_copy(update={"apptainer": profile.apptainer.model_copy(update={"work_binds": binds})})
    plan = _no_network_codex_plan(h, tmp_path)
    runtime = h.runtime.ApptainerAgentRuntime(
        SimpleNamespace(
            profile=profile,
            run_id="native-run",
            sif_path=tmp_path / "task.sif",
            agent_binary=Path(sys.executable),
            agent_launcher="codex",
            agent_companions=(),
            agent_auth=None,
            agent_version="0.162.1",
        ),
        plan,
    )
    commands: list[tuple[str, ...]] = []

    def fake_run(command, **_options):
        commands.append(tuple(command))
        return h.AgentRunResult(exit_code=0, output="codex-cli 0.162.1\n")

    monkeypatch.setattr(runtime, "_run", fake_run)
    # The Work isolation check (cluster/bluevela/runtime.py _check_isolation,
    # since harness 4e59f4e) probes a real Work container and reads the
    # host's mount table; test_policies.py checks the profile against its
    # rules. These tests are about the Codex binds only.
    monkeypatch.setattr(runtime, "_check_isolation", lambda: None)
    return runtime, plan, system_config, commands


def _install_hooks(h, runtime, plan):
    h.RSILoopAgentAdapter(_config(h), runtime=runtime).install_hooks(h.AgentHookRequest(
        run_plan=plan, container=runtime.work_ref, submit_url="http://127.0.0.1:43123", token="runtime-only-token",
    ))


def _binds(command: tuple[str, ...]) -> list[tuple[str, str, bool]]:
    binds = []
    for option, value in pairwise(command):
        if option != "--bind":
            continue
        read_only = value.endswith(":ro")
        source, target = value.removesuffix(":ro").split(":", 1)
        binds.append((source, target, read_only))
    return binds


def _environment(command: tuple[str, ...]) -> dict[str, str]:
    return dict(value.split("=", 1) for option, value in pairwise(command) if option == "--env")


def test_codex_system_config_file_bind_follows_the_harness_stop_hook_binds(h, tmp_path, monkeypatch):
    runtime, plan, system_config, commands = _runtime_with_system_config(h, tmp_path, monkeypatch)
    runtime.initialize()
    _install_hooks(h, runtime, plan)
    assert ("/usr/local/bin/codex", "--version") in commands

    command = runtime._base_command(
        devices=(),
        extra_binds=(),
        mount_workspace=True,
        mount_agent_home=True,
        network_mode="no-network",
        phase="work",
    )
    binds = _binds(command)
    targets = [target for _source, target, _read_only in binds]

    hooks = targets.index("/etc/codex/hooks.json")
    config = targets.index(str(SYSTEM_CONFIG))
    assert hooks < config
    assert binds[hooks][2] is True
    assert binds[config] == (str(system_config), str(SYSTEM_CONFIG), True)
    assert "/tmp/rsi-loop-codex-stop-hook.sh" in targets
    # A directory bind would hide the harness hooks.json bound before it.
    assert "/etc/codex" not in targets
    # Without --agent-auth nothing is mounted over the Codex home.
    assert not any(target.startswith("/home/agent/.codex") for target in targets)
    # Container variables go as APPTAINERENV_* since harness 4e59f4e, not argv.
    assert not _environment(command)
    environment = runtime._container_environment(
        devices=(), environment={"CODEX_HOME": "/elsewhere/.codex"}, mount_agent_home=True,
        declared="no-network", phase="work",
    )
    assert environment["CODEX_HOME"] == "/home/agent/.codex"


def test_codex_system_config_bind_stays_out_of_the_judge(h, tmp_path, monkeypatch):
    runtime, _plan, _system_config, _commands = _runtime_with_system_config(h, tmp_path, monkeypatch)

    command = runtime._base_command(
        devices=(),
        extra_binds=(),
        mount_workspace=False,
        mount_agent_home=False,
        network_mode="no-network",
        phase="judge",
    )

    assert not any(target.startswith("/etc/codex") for _source, target, _ro in _binds(command))


def test_codex_cluster_user_config_names_no_model_provider(h, tmp_path, monkeypatch):
    runtime, plan, _system_config, _commands = _runtime_with_system_config(h, tmp_path, monkeypatch)
    runtime.initialize()
    _install_hooks(h, runtime, plan)

    # The user layer in CODEX_HOME takes precedence over the system layer, so
    # it must not name a provider, model or endpoint of its own.
    append = (plan.paths.logs / "_codex_config_append.toml").read_text()
    assert append.split() == ["[features]", "hooks", "=", "true"]


def test_codex_gateway_environment_carries_only_the_work_token(loop, tmp_path):
    plan = _no_network_codex_plan(loop, tmp_path)

    prepared = loop.RSILoopAgentAdapter(_config(loop)).prepare(
        loop.AgentPrepareRequest(run_plan=plan, prompt_path=(tmp_path / "prompt.md").resolve())
    )

    environment = dict(prepared.environment)
    assert environment["OPENAI_API_KEY"] == WORK_TOKEN
    assert environment["OPENAI_BASE_URL"] == GATEWAY
    assert "CODEX_API_KEY" not in environment
    # Harness b30cbe3: the session store link, then the launch with the
    # provider flags; the URL and the key stay in the environment, not argv.
    store, launch = prepared.command[2].split("\n")
    assert store.startswith('mkdir -p "$HOME/.codex-sessions" "$HOME/.codex"') and store.endswith("&&")
    assert launch == (
        "exec codex exec -c 'model_reasoning_effort=\"xhigh\"' "
        '-c web_search="disabled" -c allow_login_shell=false -c features.shell_snapshot=false '
        + loop.codex._PROVIDER_FLAGS
        + " --model gpt-test --dangerously-bypass-approvals-and-sandbox "
        '"$(cat /tmp/rsi-agent-prompt.md)"'
    )
    assert WORK_TOKEN not in prepared.command[2] and GATEWAY not in prepared.command[2]


def test_codex_gateway_provider_pin_is_the_agent_api_base_url(h, tmp_path):
    urls = h.runtime._agent_provider_urls(
        SimpleNamespace(agent_auth=None),
        _no_network_codex_plan(h, tmp_path),
        SimpleNamespace(agent_api_key=WORK_TOKEN, agent_api_base_url=GATEWAY, http_proxy=None, https_proxy=None),
    )

    assert urls == (GATEWAY,)
