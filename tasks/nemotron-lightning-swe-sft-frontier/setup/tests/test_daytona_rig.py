"""Offline test of setup/daytona_rig.py (WP-v3-7): the rig runs the bundled
RSI-Harness's broker with the harness's own fake remote client
(``RSI-Harness/tests/remote_fake.py``, as Daytona's), which keeps the run's
sandbox ledger as the harness's Daytona client does; the d153 broker client
(``d153nel.broker``) pulls, creates, execs and destroys an env through the
rig's socket.

The bundled harness needs its dependencies (``docker``, ``pydantic``): run
this with the harness venv, e.g. ``<harness venv>/bin/python -m pytest
setup/tests/test_daytona_rig.py`` (``uv sync --frozen --extra daytona
--group test`` in a copy of ``RSI-Harness``); elsewhere the harness parts
skip.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import shutil
import sys
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
REPO = ROOT.parent
sys.path.insert(0, str(ROOT / "setup"))
sys.path.insert(0, str(ROOT / "environment" / "tools"))

import daytona_rig  # noqa: E402


def harness_fake():
    daytona_rig.harness_importable()
    try:
        import rsi_harness.runtime.sandbox_remote  # noqa: F401 (needs the harness's dependencies)
    except Exception as error:  # noqa: BLE001
        pytest.skip(f"the bundled harness does not import here ({type(error).__name__}); use the harness venv")
    spec = importlib.util.spec_from_file_location("rsi_harness_remote_fake",
                                                  REPO / "RSI-Harness" / "tests" / "remote_fake.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # its dataclasses resolve their module
    spec.loader.exec_module(module)

    class LedgerFake(module.RemoteFake):
        """Daytona's fake, keeping the run's ledger as SdkDaytonaClient does."""

        ledger = None

        def create(self, template, *, timeout, metadata, allow_internet, allow_out=()):
            name = f"d153-{metadata['rsi_env_id']}"
            if self.ledger is not None:
                self.ledger.creating(name, metadata)
            sandbox_id = super().create(template, timeout=timeout, metadata=metadata,
                                        allow_internet=allow_internet, allow_out=allow_out)
            if self.ledger is not None:
                self.ledger.created(name, sandbox_id)
            return sandbox_id

        def kill(self, sandbox_id):
            super().kill(sandbox_id)
            if self.ledger is not None:
                self.ledger.ended("deleted", sandbox_id=sandbox_id)

    return LedgerFake, module.DAYTONA


def test_the_rig_policy_is_the_committed_one_at_small_caps(tmp_path):
    text = daytona_rig.policy_text("/keys/daytona", live=2, lifetime_sec=900)
    policy = tomllib.loads(text)
    committed = tomllib.loads(daytona_rig.POLICY.read_text())
    host = policy["environments"]["host"]
    assert host["backend"] == "daytona" and host["daytona"]["api_key_file"] == "/keys/daytona"
    assert host["daytona"]["target"] == committed["environments"]["host"]["daytona"]["target"]
    # the policy's queue_timeout "off" reaches the rig's broker (harness pull request 48): no create asks for one
    assert host["daytona"]["queue_timeout"] == "off" == daytona_rig.policy_queue_timeout()
    without = tmp_path / "without.toml"
    without.write_text(daytona_rig.POLICY.read_text().replace('queue_timeout = "off"\n', ""))
    assert daytona_rig.policy_queue_timeout(without) == "auto"  # the harness default
    for name in ("work", "judge"):
        phase, base = policy["environments"][name], committed["environments"][name]
        assert (phase["max_envs_live"], phase["max_cpus_live"], phase["max_disk_mb_live"]) == (2, 8, 20480)
        assert (phase["cpus_per_container"], phase["memory_mb_per_container"], phase["disk_mb_per_container"]) == \
            daytona_rig.SHAPE
        assert phase["network"] == base["network"] and phase["max_env_lifetime_sec"] == 900
        assert phase["max_exec_output_bytes"] == base["max_exec_output_bytes"]
    assert policy["environments"]["run_limits"] == committed["environments"]["run_limits"]
    for bad in ({"live": 0}, {"live": 9}, {"lifetime_sec": 10}):
        with pytest.raises(daytona_rig.RigError):
            daytona_rig.policy_text("/k", **bad)
    with pytest.raises(daytona_rig.RigError, match="key file"):
        daytona_rig.Rig(tmp_path, key_file="")


def test_the_rig_serves_the_bundled_broker_and_the_run_ledger(tmp_path, monkeypatch):
    fake_class, daytona = harness_fake()
    from d153nel import broker as brokermod

    key = tmp_path / "key"
    key.write_text("dtn_" + "0" * 40 + "\n")
    fake = fake_class(tmp_path / "fake", **daytona)
    image = "mirror.gcr.io/library/busybox@sha256:" + "a" * 64
    path = "/usr/local/bin:/usr/bin:/bin"
    if shutil.which("setsid") is None:  # macOS: the fake runs the group script for real
        shim = tmp_path / "shim"
        shim.mkdir()
        (shim / "setsid").write_text(f"#!{sys.executable}\nimport os, sys\nos.setsid()\n"
                                     "os.execvp(sys.argv[1], sys.argv[1:])\n")
        (shim / "setsid").chmod(0o755)
        path = f"{shim}:{path}"
    fake.image_configs[image] = {"Env": [f"PATH={path}", "LANG=C.UTF-8"]}
    rig = daytona_rig.Rig(tmp_path / "runs", key_file=str(key), lifetime_sec=600, deadline_sec=600,
                          client_factory=lambda credentials, settings: fake,
                          remote_client=lambda settings: fake)
    env = rig.start()
    assert set(env) == {"RSI_SANDBOX_SOCKET", "RSI_SANDBOX_TOKEN", "RSI_SANDBOX_PYTHONPATH"}
    assert (rig.run_dir / "endpoint.env").stat().st_mode & 0o777 == 0o600
    try:
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        # another test may have left its stand in client cached under the same name
        monkeypatch.delitem(sys.modules, "rsi_sandbox_client", raising=False)
        wire = brokermod.load_client_module(env["RSI_SANDBOX_PYTHONPATH"])

        async def flow() -> bytes:
            broker = brokermod.AsyncBroker(wire.SandboxClient(), wire=wire, threads=8)
            try:
                pulled = await broker.pull(image, quota_max_sec=60)
                spec = {"version": 1, "network": "none", "lifetime_sec": 300, "disk_mb": 10240,
                        "services": {"main": {"image": pulled.handle, "command": ["sleep", "600"],
                                              "working_dir": "/", "user": "root", "cpus": 4,
                                              "memory_mb": 8192}}}
                created = await broker.call("env_create", spec, wait_quota=True, quota_max_sec=60)
                env_id = created["env_id"]
                await broker.call("env_start", env_id, 60, wait_quota=True, quota_max_sec=60)
                status = await broker.call("wait_env", env_id, 60)
                assert status.get("state") == "ready", status
                outcome = await broker.run(env_id, ["sh", "-c", "echo rig"], timeout_sec=60)
                await broker.call("env_destroy", env_id)
                return outcome.stdout
            finally:
                broker.close()

        assert asyncio.run(flow()).strip() == b"rig"
    finally:
        proof = rig.close()
    assert proof["clean"], proof
    records = [json.loads(line) for line in rig.ledger_path.read_text().splitlines()]
    assert [r["event"] for r in records] == ["create", "created", "end"]
    assert records[0]["metadata"]["rsi_run_id"] == rig.run_id and records[2]["outcome"] == "deleted"
    assert json.loads((rig.run_dir / "cleanup.json").read_text())["clean"]
    assert not (rig.run_dir / "endpoint.env").exists()
    assert json.loads((rig.run_dir / "rig.json").read_text())["shape"] == list(daytona_rig.SHAPE)
