"""Tests of the environment route's AutoEnvScaling glue (setup/env_route/aes_adapter.py).

They need the pinned AutoEnvScaling fork importable (with tomli_w and
Harbor 0.23.0) and skip otherwise, as in the task's own venv. Run them in the
operator's AutoEnvScaling venv:
``PYTHONDONTWRITEBYTECODE=1 <aes venv>/bin/python -m pytest -q setup/tests/test_envroute_aes.py``.

Fakes: a local stand in for the Daytona sandbox backend (commands run on this
machine, sandbox paths inside a temporary directory, as the fork's own episode
tests do), a scripted Codex (a script that reads the d153 prompt and the
staged workspace, writes a Harbor task and prints Codex JSON events, parsed by
the fork's real Codex harness), and a fake Harbor runner and validation for
the trials. No network, no Daytona, no model.
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
import tomllib
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.dont_write_bytecode = True
for sub in ("setup",):
    if str(ROOT / sub) not in sys.path:
        sys.path.insert(0, str(ROOT / sub))

pytest.importorskip("autoenvscaling")
pytest.importorskip("tomli_w")

from autoenvscaling.config import Settings  # noqa: E402
from autoenvscaling.proposer.episode import EpisodeLayout  # noqa: E402
from autoenvscaling.proposer.harnesses.base import HarnessLaunch  # noqa: E402
from autoenvscaling.proposer.harnesses.codex import CodexHarness  # noqa: E402
from autoenvscaling.results import CheckResult, ValidationReport  # noqa: E402
from autoenvscaling.sandbox.base import ExecResult  # noqa: E402
from autoenvscaling.validation.harbor_runner import RunResult, TrialOutcome  # noqa: E402

from env_route import aes_adapter  # noqa: E402
from env_route import config as route_config  # noqa: E402

FAKE_CODEX = r'''
import json, pathlib, sys
prompt = open(sys.argv[1]).read()
ws = pathlib.Path.cwd()
seen = {
    "skill_first": prompt.startswith("# Skill: create-task"),
    "direction": "Direction: **harder**" in prompt,
    "parent_named": "env-1761800000-0123456789ab" in prompt,
    "no_pass_rate": "pass rate" not in prompt.lower(),
    "no_failure": "common failure" not in prompt.lower(),
    "no_solver_tool": "solver_model" not in prompt,
    "no_rollouts_dir": "past_rollouts/failed" not in prompt,
    "revision": "# Revision 1 of 2" in prompt,
    "assignment": json.loads((ws / "assignment" / "assignment.json").read_text()),
    "assignment_md": (ws / "assignment" / "ASSIGNMENT.md").read_text(),
    "parent_files": sorted(p.name for p in (ws / "past_environments" / "env-1761800000-0123456789ab").iterdir()),
    "feedback": (ws / "feedback" / "FEEDBACK.md").read_text() if (ws / "feedback" / "FEEDBACK.md").exists() else None,
}
task = ws / "output" / "tasks" / "ledger"
for rel, text in {"task.toml": "[task]\nname = 'demo/ledger'\n", "instruction.md": "Merge the ledgers.\n",
                  "environment/Dockerfile": "FROM busybox\n", "solution/solve.sh": "#!/bin/sh\n",
                  "tests/test.sh": "#!/bin/sh\n"}.items():
    (task / rel).parent.mkdir(parents=True, exist_ok=True)
    (task / rel).write_text(text)
(ws / "memory" / "notes.md").write_text("kept across episodes")
print(json.dumps({"type": "item.completed", "item": {"id": "i1", "type": "agent_message", "text": json.dumps(seen)}}))
print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 1200, "cached_input_tokens": 200,
                                                      "output_tokens": 300}}))
'''


class LocalSandbox:
    def __init__(self, spec):
        self.spec, self.terminated = spec, False

    async def exec(self, *cmd, timeout_s=None, workdir=None, env=None):
        proc = await asyncio.create_subprocess_exec(
            *cmd, cwd=workdir if workdir and os.path.isdir(workdir) else None, env={**os.environ, **(env or {})},
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        out, err = await asyncio.wait_for(proc.communicate(), timeout_s)
        return ExecResult(proc.returncode, out.decode(), err.decode())

    async def write_file(self, remote_path, data):
        Path(remote_path).parent.mkdir(parents=True, exist_ok=True)
        Path(remote_path).write_bytes(data)

    async def read_file(self, remote_path):
        return Path(remote_path).read_bytes()

    async def upload_dir(self, local_dir, remote_dir):
        shutil.copytree(local_dir, remote_dir, dirs_exist_ok=True)

    async def download_dir(self, remote_dir, local_dir):
        if not Path(remote_dir).is_dir():
            raise FileNotFoundError(remote_dir)
        shutil.copytree(remote_dir, local_dir, dirs_exist_ok=True)

    async def terminate(self):
        self.terminated = True


class LocalBackend:
    """Each create is a fresh sandbox: the sandbox root of the layout starts empty, as on Daytona."""

    name = "local"

    def __init__(self, root=None):
        self.root = root
        self.sandboxes = []

    async def create(self, spec):
        if self.root is not None:
            shutil.rmtree(self.root, ignore_errors=True)
        Path(spec.workdir).mkdir(parents=True, exist_ok=True)
        self.sandboxes.append(LocalSandbox(spec))
        return self.sandboxes[-1]


class FakeCodex(CodexHarness):
    """The fork's Codex harness (its log parser) with a script instead of the codex CLI."""

    def __init__(self, script):
        self.script = script

    def prepare(self, *, model, prompt_file, run_dir, workdir, env):
        assert env.get("OPENAI_API_KEY") == "proposer-gateway-token"
        return HarnessLaunch(command=f"{sys.executable} {self.script} {prompt_file}")


def secret(path, value):
    path.write_text(value + "\n")
    path.chmod(0o600)
    return path


def make_cfg(tmp_path):
    raw = {"state_dir": str(tmp_path / "state"), "signing_key_file": str(tmp_path / "receipt.key"),
           "proposer": {"route": "chatgpt", "chatgpt_auth_file": str(tmp_path / "login.json"),
                        "gateway_token_file": str(secret(tmp_path / "token", "proposer-gateway-token")),
                        "base_url_file": str(tmp_path / "base_url"), "blocked_hosts": ["tbench.ai"]},
           "daytona": {"key_file": str(secret(tmp_path / "route.key", "dtn_route")), "organization": "route-org",
                       "proposer": {"key_file": str(secret(tmp_path / "proposer.key", "dtn_proposer")),
                                    "organization": "route-proposer-org"}},
           "image": {"builder": "command", "command": ["true"], "registry": "registry.example.invalid",
                     "namespace": "d153-envs"}}
    (tmp_path / "base_url").write_text("http://127.0.0.1:9/agent\n")
    path = tmp_path / "route.json"
    path.write_text(json.dumps(raw))
    return route_config.Config(path)


def test_configure_environment_points_the_fork_at_the_route_only(tmp_path):
    cfg = make_cfg(tmp_path)
    env = {"DAYTONA_API_KEY": "work-org-key", "AES_SOLVER_BASE_URL": "http://policy", "SERPER_API_KEY": "x"}
    aes_adapter.configure_environment(cfg, env)
    assert "DAYTONA_API_KEY" not in env and "AES_SOLVER_BASE_URL" not in env and "SERPER_API_KEY" not in env
    assert env["DAYTONA_API_KEY_FILE"] == str(cfg.daytona_key_file)
    assert env["DAYTONA_PROPOSER_API_KEY_FILE"] == str(cfg.proposer_daytona_key_file) != env["DAYTONA_API_KEY_FILE"]
    proposer = aes_adapter.proposer_environment(cfg, env)
    assert "DAYTONA_API_KEY_FILE" not in proposer and proposer["AES_DAYTONA_LEDGER"] == str(cfg.proposer_ledger)
    # the fork forwards the proposer key alone into the proposer sandbox
    from autoenvscaling.proposer.episode import EpisodeRunner
    settings = Settings()
    settings.sandbox.backend = settings.sandbox.harbor_env = "daytona"
    runner = EpisodeRunner(settings, backend=object(), host_env=proposer)
    forwarded = runner.forwarded_env(CodexHarness())
    assert forwarded.get("DAYTONA_API_KEY") == "dtn_proposer" and "dtn_route" not in json.dumps(forwarded)
    assert env["OPENAI_API_KEY"] == "proposer-gateway-token" and env["AES_CODEX_REASONING_EFFORT"] == "xhigh"
    assert env["AES_CODEX_CONTEXT_WINDOW"] == "500000" and env["AES_PROPOSER_BLOCKED_HOSTS"] == "tbench.ai"
    assert env["AES_RUN_ID"] == "d153-envroute" and env["AES_DAYTONA_LEDGER"].endswith("daytona-ledger.jsonl")


def test_d153_episode_stages_parent_and_direction_only(tmp_path):
    cfg = make_cfg(tmp_path)
    image = tmp_path / "image"
    for name in ("create-task", "auto_env_scaling"):
        (image / "skills" / name).mkdir(parents=True)
        (image / "skills" / name / "SKILL.md").write_text(f"The {name} skill.\n")
    (image / "tools").mkdir()
    layout = EpisodeLayout(workspace=str(tmp_path / "sb" / "workspace"), run_dir=str(tmp_path / "sb" / "run"),
                           image_skills=str(image / "skills"), image_tools=str(image / "tools"),
                           base_path=os.environ["PATH"])
    script = tmp_path / "fake_codex.py"
    script.write_text(FAKE_CODEX)
    settings = Settings()
    settings.sandbox.proposer_timeout_s = 60
    parent = tmp_path / "parent"
    for rel in ("instruction.md", "task.toml", "environment/Dockerfile", "solution/solve.sh", "tests/test.sh"):
        (parent / rel).parent.mkdir(parents=True, exist_ok=True)
        (parent / rel).write_text("x\n")
    backend = LocalBackend(tmp_path / "sb")
    proposer = aes_adapter.AesProposer(cfg, settings, backend=backend, harness=FakeCodex(script),
                                       runner_kwargs={"layout": layout, "poll_s": 0.05,
                                                      "host_env": {"OPENAI_API_KEY": "proposer-gateway-token"}})

    async def episodes():
        first = await proposer.run(chain_id="chn-1761800000-0123456789ab", revision=0,
                                   parent="env-1761800000-0123456789ab", parent_dir=parent, direction="harder",
                                   previous_task_dir=None, feedback=None, out_dir=tmp_path / "w" / "r0" / "episode")
        second = await proposer.run(chain_id="chn-1761800000-0123456789ab", revision=1,
                                    parent="env-1761800000-0123456789ab", parent_dir=parent, direction="harder",
                                    previous_task_dir=first.task_dir, feedback="A new variant is requested.",
                                    out_dir=tmp_path / "w" / "r1" / "episode")
        return first, second

    first, second = asyncio.run(episodes())
    assert first.infra_error is None and first.task_dir is not None and first.task_dir.is_dir()
    assert first.usage["input_tokens"] == 1200 and first.usage["output_tokens"] == 300
    traj = json.loads((tmp_path / "w" / "r0" / "episode" / "trajectory.json").read_text())
    seen = json.loads(next(t["content"] for t in traj["turns"] if t["role"] == "assistant"))
    assert all(seen[k] for k in ("skill_first", "direction", "parent_named", "no_pass_rate", "no_failure",
                                 "no_solver_tool", "no_rollouts_dir"))
    assert not seen["revision"] and seen["feedback"] is None
    assert seen["assignment"] == {"assignment_id": "chn-1761800000-0123456789ab-r0",
                                  "parent_task_id": "env-1761800000-0123456789ab", "direction": "harder"}
    assert "pass rate" not in seen["assignment_md"].lower() and "Direction: **harder**" in seen["assignment_md"]
    assert seen["parent_files"] == ["environment", "instruction.md", "solution", "task.toml", "tests"]
    seen2 = json.loads(next(t["content"] for t in json.loads(
        (tmp_path / "w" / "r1" / "episode" / "trajectory.json").read_text())["turns"] if t["role"] == "assistant"))
    assert seen2["revision"] and seen2["feedback"] == "A new variant is requested."
    assert (Path(cfg.state_dir) / "proposer_state" / "memory" / "notes.md").read_text() == "kept across episodes"
    assert not list(Path(cfg.state_dir).glob(".proposer_state.*"))  # merged and swapped in, no leftovers
    assert all(s.terminated for s in backend.sandboxes)
    # outside a d153 episode the fork's own prompt builder is used unchanged
    from autoenvscaling.proposer import episode as episode_mod
    assert episode_mod.build_prompt.d153 and aes_adapter.PROMPT.get() is None


def test_offline_copy_turns_the_network_off(tmp_path):
    task = tmp_path / "task"
    (task / "environment").mkdir(parents=True)
    (task / "task.toml").write_text('[environment]\nnetwork_mode = "allowlist"\nallowed_hosts = ["pypi.org"]\n'
                                    '[agent]\nnetwork_mode = "public"\n')
    (task / "environment" / "Dockerfile").write_text("FROM busybox\n")
    staged = aes_adapter.offline_copy(task, tmp_path / "offline")
    config = tomllib.loads((staged / "task.toml").read_text())
    assert config["environment"] == {"network_mode": "no-network"} and "network_mode" not in config["agent"]
    pin = "gate.example.invalid/k/registry.example.invalid/d153-envs/env-x@sha256:" + "a" * 64
    staged = aes_adapter.offline_copy(task, tmp_path / "offline2", image=pin)
    assert tomllib.loads((staged / "task.toml").read_text())["environment"] == {"network_mode": "no-network",
                                                                                "docker_image": pin}
    # Harbor hashes docker_image only for an empty environment/: the trials must run the pin, not a Dockerfile build.
    assert (staged / "environment").is_dir() and not any((staged / "environment").iterdir())
    assert (task / "environment" / "Dockerfile").is_file()
    from harbor.environments.definition import environment_content_hash
    other = pin.replace("a" * 64, "b" * 64)
    assert environment_content_hash(staged / "environment", docker_image=pin) != \
        environment_content_hash(staged / "environment", docker_image=other)
    offline = aes_adapter.AesOffline(make_cfg(tmp_path), Settings(), runner_factory=lambda work: None)
    with pytest.raises(ValueError):  # never a rebuild: the pushed image by its digest only
        asyncio.run(offline.verify(task, tmp_path / "w", reference_required=True, image="busybox:latest"))
    assert tomllib.loads((task / "task.toml").read_text())["environment"]["network_mode"] == "allowlist"


def test_tmax_converter_takes_one_named_task(tmp_path):
    archive = tmp_path / "tasks.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        for tid in ("t001", "t002"):
            zf.writestr(f"{tid}/container.def", "Bootstrap: docker\nFrom: python:3.12-slim\n%post\n    true\n")
            zf.writestr(f"{tid}/task.json", json.dumps({"description": f"Task {tid}.", "domain": "data"}))
            zf.writestr(f"{tid}/test_final_state.py", "def test_x():\n    assert True\n")
    out = aes_adapter.convert_tmax(archive, "t002", tmp_path / "out")
    assert out.task == "t002" and out.stub_solution and out.converter == "tmax-zip"
    assert (out.task_dir / "instruction.md").read_text() == "Task t002."
    from env_route.sources import SourceRefused
    with pytest.raises(SourceRefused):
        aes_adapter.convert_tmax(archive, None, tmp_path / "o2")
    with pytest.raises(SourceRefused):
        aes_adapter.convert_tmax(archive, "t999", tmp_path / "o3")


def test_validator_reports_a_stub_reference_and_keeps_the_empty_bar(tmp_path):
    cfg = make_cfg(tmp_path)
    settings = Settings()

    class Runner:
        def __init__(self, rewards):
            self.rewards = list(rewards)

        async def run(self, task_dir, agent, *, n_attempts=1, label="trial", **kwargs):
            return RunResult(outcomes=[TrialOutcome(trial_name=label, reward=self.rewards.pop(0))])

    async def review(task, settings, *, checks=None, reviewer=None, heldout=None, runner=None):
        assert tuple(checks) == ("contamination", "rubric_review")
        return ValidationReport(task.task_id, [CheckResult("contamination", True), CheckResult("rubric_review", True)])

    validator = aes_adapter.AesValidator(cfg, settings, runner_factory=lambda work: Runner([0.0, 0.0]), review=review)
    validator.reviewer = lambda: None
    validator.heldout = lambda: None
    task = tmp_path / "task"
    for rel in ("instruction.md", "task.toml", "environment/Dockerfile", "solution/solve.sh", "tests/test.sh"):
        (task / rel).parent.mkdir(parents=True, exist_ok=True)
        (task / rel).write_text("x\n")
    result = asyncio.run(validator.validate(task, tmp_path / "work", reference_required=False))
    assert result.passed and result.reviewed
    assert [c.name for c in result.checks] == ["build", "reference_solution", "empty_solution", "contamination",
                                               "rubric_review"]
    validator.runner_factory = lambda work: Runner([0.0, 0.75])
    failed = asyncio.run(validator.validate(task, tmp_path / "work2", reference_required=False))
    assert not failed.passed and failed.checks[-1].name == "empty_solution" and not failed.reviewed


class RecordingSandbox(LocalSandbox):
    writes = []

    async def write_file(self, remote_path, data):
        RecordingSandbox.writes.append(remote_path)
        await super().write_file(remote_path, data)


class RecordingBackend(LocalBackend):
    async def create(self, spec):
        Path(spec.workdir).mkdir(parents=True, exist_ok=True)
        self.sandboxes.append(RecordingSandbox(spec))
        return self.sandboxes[-1]


class FakePusher:
    def __init__(self):
        self.pushed = []

    async def push(self, tar_path, repository, tag):
        self.pushed.append((Path(tar_path).read_bytes(), repository, tag))
        return "sha256:" + "e" * 64


def test_daytona_builder_holds_no_credential_and_the_host_pushes(tmp_path):
    cfg = make_cfg(tmp_path)
    cfg.builder_image = "builder@sha256:" + "a" * 64
    # A kaniko stand in: it records what a RUN line could read in the builder, then writes the image tarball.
    builder_script = tmp_path / "fake_kaniko.sh"
    builder_script.write_text('#!/bin/sh\nset -e\nfind "$1" -maxdepth 4 -type f | sort > "$2.seen"\n'
                              'printf "image-bytes" > "$2"\n')
    builder_script.chmod(0o755)
    cfg.raw["image"]["builder_argv"] = [str(builder_script), "{root}", "{tar_path}"]
    backend = RecordingBackend()
    pusher = FakePusher()
    builder = aes_adapter.DaytonaBuilder(cfg, Settings(), backend=backend, pusher=pusher)
    builder.root = str(tmp_path / "sb")
    builder.argv = [a.replace("{root}", builder.root) for a in builder.argv]
    context = tmp_path / "task" / "environment"
    context.mkdir(parents=True)
    (context / "Dockerfile").write_text("FROM busybox\nRUN cat /kaniko/.docker/config.json || true\n")
    built = asyncio.run(builder.build(context, context / "Dockerfile", "d153-envs/env-0123", "chn-1-r0"))
    assert built.digest == "sha256:" + "e" * 64 and built.repository == "d153-envs/env-0123"
    assert pusher.pushed == [(b"image-bytes", "d153-envs/env-0123", "chn-1-r0")]
    assert RecordingSandbox.writes == []  # no credential (nor any other file) written into the builder
    seen = (tmp_path / "sb" / "out" / "image.tar.seen").read_text()
    assert "config.json" not in seen and "Dockerfile" in seen
    assert all(s.terminated for s in backend.sandboxes)
    assert not (Path(cfg.state_dir) / "builds" / "chn-1-r0").exists()  # the host's copy of the tarball is removed
    with pytest.raises(route_config.ConfigError):
        bad = json.loads((tmp_path / "route.json").read_text())
        bad["image"]["push_auth_file"] = str(tmp_path / "auth.json")
        (tmp_path / "route.json").write_text(json.dumps(bad))
        route_config.Config(tmp_path / "route.json")


def test_e2b_proposer_gets_its_team_key_only(tmp_path):
    cfg = make_cfg(tmp_path)
    raw = json.loads(cfg.path.read_text())
    raw["sandbox_provider"] = "e2b"
    raw["e2b"] = {"key_file": raw.pop("daytona")["key_file"], "team": "route-adm",
                  "proposer": {"key_file": str(secret(tmp_path / "proposer.key", "e2b_proposer")), "team": "route-prop"}}
    cfg.path.write_text(json.dumps(raw))
    cfg = route_config.Config(cfg.path)
    env = aes_adapter.configure_environment(cfg, {"E2B_API_KEY": "work-team-key"})
    assert env["E2B_API_KEY"] == "dtn_route"
    proposer = aes_adapter.proposer_environment(cfg, env)
    from autoenvscaling.proposer.episode import EpisodeRunner
    settings = Settings()
    settings.sandbox.backend = settings.sandbox.harbor_env = "e2b"
    cfg.aes_settings = tmp_path / "aes.toml"
    cfg.aes_settings.write_text('[sandbox]\nbackend = "daytona"\nharbor_env = "daytona"\nproposer_timeout_s = 7200\n')
    with pytest.raises(ValueError):
        aes_adapter.load_settings(cfg, "")
    cfg.aes_settings.write_text(cfg.aes_settings.read_text().replace("daytona", "e2b"))
    assert aes_adapter.load_settings(cfg, "").sandbox.backend == "e2b"
    runner = EpisodeRunner(settings, backend=object(), host_env=proposer)
    forwarded = runner.forwarded_env(CodexHarness())
    assert forwarded.get("E2B_API_KEY") == "e2b_proposer" and "dtn_route" not in json.dumps(forwarded)
    pytest.importorskip("e2b")
    backend = aes_adapter.proposer_backend(cfg, settings, proposer)
    assert backend._sdk().AsyncSandbox._api_key == "e2b_proposer"


def test_e2b_trial_sandbox_gets_its_workdir(tmp_path):
    """Harbor's E2B environment never makes the task's workdir; the route makes it after create (harbor check's
    python:3.13-slim wrapper with workdir /app failed every rubric review on E2B, 2026-11-08)."""
    harbor_e2b = pytest.importorskip("autoenvscaling.sandbox.harbor_e2b")
    calls = []

    class FakeCommands:
        async def run(self, cmd, **kwargs):
            calls.append((cmd, kwargs))

    class Env:
        task_env_config = type("C", (), {"workdir": "/app dir"})()
        _workdir = None
        _sandbox = None

    async def fake_create(self):
        self._sandbox = type("S", (), {"commands": FakeCommands()})()

    original = harbor_e2b.AESE2BEnvironment.__dict__.get("_create_sandbox")
    harbor_e2b.AESE2BEnvironment._create_sandbox = fake_create
    try:
        aes_adapter.install_e2b_workdir()
        aes_adapter.install_e2b_workdir()  # once only
        asyncio.run(harbor_e2b.AESE2BEnvironment._create_sandbox(Env()))
        assert calls == [("mkdir -p '/app dir'", {"cwd": "/", "user": "root", "timeout": 60})]
        env = Env()
        env.task_env_config = type("C", (), {"workdir": None})()
        asyncio.run(harbor_e2b.AESE2BEnvironment._create_sandbox(env))
        assert len(calls) == 1
    finally:
        harbor_e2b.AESE2BEnvironment._create_sandbox = original
        harbor_e2b.AESE2BEnvironment.__dict__.get("d153_workdir") and delattr(harbor_e2b.AESE2BEnvironment,
                                                                              "d153_workdir")
