#!/usr/bin/env python3
"""A Daytona broker rig on the operator host (WP-v3-7 of V3_PLAN.md): the
bundled RSI-Harness's own sandbox broker over Daytona, in this process, as
the cluster Engine wires it, so the real d153 clients run against Daytona
with no cluster job and no launch guard. The M1 rig (``setup/m1/``) stays
on E2B.

Production path this follows (the bundled harness ``ede1e7c``):

* grant: ``resolve_env_grant(task, policy, {}, 1, 1)`` and
  ``validate_cluster_sandbox(task, grant, multi_node=False)``, the cluster
  adapter's calls;
* run lease: a ``ResourceLease`` in a ``LeaseStore`` at
  ``<run_root>/<run_id>/leases`` (the cluster layout), held under the run's
  lock and mutated as the coordinator mutates it;
* ``ClusterSandbox.bind`` (``cluster/bluevela/sandbox.py``): it reads the
  key once, journals where the sandboxes are, builds the Daytona client
  (``daytona_client``), binds the run's sandbox ledger beside the lease
  (``<run_id>.sandboxes.jsonl``, ``bind_ledger``), builds
  ``remote_env_runtime`` and ``SandboxBroker`` and opens Work's
  ``SandboxServer`` endpoint;
* a Judge phase in the Engine's order (``activate_work``, ``freeze_work``,
  ``prepare_judge``, ``activate_judge``), closed by ``close_judge`` and
  ``close``;
* after the lease lock is released, ``recover_cluster_sandboxes`` (what
  ``rsi-harness recover --cluster`` runs), and the ledger must hold no open
  entry.

The endpoint's environment (``RSI_SANDBOX_SOCKET``, ``RSI_SANDBOX_TOKEN``,
``RSI_SANDBOX_PYTHONPATH``) goes to ``<run_dir>/endpoint.env`` (mode 0600);
clients (``d153nel`` layers, ``d153nel.broker`` with ``wait_quota``,
``d153rl.harbor_env``) use only the public client. The policy is the
committed ``operator-policy.daytona.toml`` with its d153 shape (4 vCPU,
8192 MiB, 10240 MiB per container) and its ``queue_timeout`` ``"off"`` (no
create asks for a queue timeout, which the organization refuses), the key file of
``D153_DAYTONA_KEY_FILE`` and small live caps (``--live``, default 2 per
phase); ``RIG_DIFFERENCES`` lists every other change. Every sandbox the
broker makes carries ``rsi_run_id`` and the other harness labels, plus the
ephemeral TTL of its env's lifetime (at most ``--lifetime-sec``), so one
the rig leaves stops and goes by itself. The key is never printed.

Run it with a Python that imports the bundled harness and its ``daytona``
extra (``uv sync --frozen --extra daytona`` in a copy of ``RSI-Harness``):

  python setup/daytona_rig.py serve --run-root DIR [--run-id ID] [--phase work|judge] [--round R]
                                    [--live 2] [--lifetime-sec 1800] [--deadline-sec 3600]

``serve`` writes ``ready`` in the run directory once the endpoint is up,
stops on SIGTERM, SIGINT, a ``stop`` file or the deadline, then closes,
recovers and writes ``cleanup.json``; exit 0 only when clean.
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import shutil
import signal
import sys
import tempfile
import threading
import time
import tomllib
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

TASK_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = TASK_ROOT.parent
HARNESS_SRC = REPO_ROOT / "RSI-Harness" / "src"
POLICY = TASK_ROOT / "operator-policy.daytona.toml"
KEY_FILE_ENV = "D153_DAYTONA_KEY_FILE"
SHAPE = (4, 8192, 10240)  # cpus, memory MiB, disk MiB per container (the Daytona ceiling)
RIG_REGISTRIES = ["mirror.gcr.io", "ghcr.io"]
TASK_SANDBOX = {
    "version": 2,
    "environments": {"work": {"network": ["none"], "pull": True},
                     "judge": {"network": ["none", "public"], "pull": True}},
}
RIG_DIFFERENCES = [
    "No RunCoordinator, Work container, agent or Judge container: the rig writes the run lease itself (the "
    "same ResourceLease fields, mutated under the run lock) and calls ClusterSandbox.bind directly.",
    "Clients are processes of the operator host, not Apptainer containers: RSI_SANDBOX_SOCKET and "
    "RSI_SANDBOX_PYTHONPATH name the endpoint directory under the host's temporary directory.",
    "Live caps are the rig's (--live per phase, at most 4 vCPU, 8 GiB and 10 GiB each); shapes, networks, "
    "output and byte limits are the committed policy's.",
    "Work pulls from mirror.gcr.io and ghcr.io directly (no image gate on the operator host); the policy's "
    "Work registry is the gate's name.",
    "Env lifetimes are capped at --lifetime-sec, so a sandbox the rig leaves stops (and, ephemeral, goes) "
    "within that time.",
    "The cleanup proof runs recover_cluster_sandboxes in this process after the lease lock is released; "
    "production runs recover from the CLI after the job ends.",
]


class RigError(RuntimeError):
    pass


def harness_importable() -> None:
    """Make the bundled harness importable (unless one is loaded already)."""
    if "rsi_harness" not in sys.modules and str(HARNESS_SRC) not in sys.path:
        sys.path.insert(0, str(HARNESS_SRC))


def _toml_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, str):
        return json.dumps(value)
    if isinstance(value, list):
        return "[" + ", ".join(_toml_value(v) for v in value) + "]"
    raise RigError(f"cannot write {type(value).__name__} to TOML")


def dump_toml(data: dict, prefix: str = "") -> str:
    """The policy's own TOML subset: tables of scalars and lists."""
    lines = [f"{key} = {_toml_value(value)}" for key, value in data.items() if not isinstance(value, dict)]
    out = "\n".join(lines) + ("\n" if lines else "")
    for key, value in data.items():
        if isinstance(value, dict):
            name = f"{prefix}.{key}" if prefix else key
            scalars = {k: v for k, v in value.items() if not isinstance(v, dict)}
            if scalars or not value:
                out += f"\n[{name}]\n" + "".join(f"{k} = {_toml_value(v)}\n" for k, v in scalars.items())
            out += dump_toml({k: v for k, v in value.items() if isinstance(v, dict)}, name)
    return out


def policy_text(key_file: str | os.PathLike, *, live: int = 2, lifetime_sec: int = 1800,
                prefix: str = "d153", base: Path = POLICY) -> str:
    """The committed Daytona policy at the rig's caps (see the module)."""
    if not 1 <= live <= 8:
        raise RigError("--live must be 1 to 8 sandboxes per phase")
    if not 300 <= lifetime_sec <= 86340:
        raise RigError("--lifetime-sec must be 300 to 86340")
    policy = tomllib.loads(Path(base).read_text())
    host = policy["environments"]["host"]
    if host.get("backend") != "daytona":
        raise RigError(f"{base}: not a Daytona policy")
    host["daytona"]["api_key_file"] = str(key_file)
    host["daytona"]["template_prefix"] = prefix
    for name in ("work", "judge"):
        phase = policy["environments"][name]
        shape = (phase["cpus_per_container"], phase["memory_mb_per_container"], phase["disk_mb_per_container"])
        if shape != SHAPE:
            raise RigError(f"{base}: {name} shape {shape}, expected the d153 shape {SHAPE}")
        phase.update(max_envs_live=live, max_containers_live=live, max_cpus_live=live * SHAPE[0],
                     max_memory_mb_live=live * SHAPE[1], max_disk_mb_live=live * SHAPE[2],
                     max_execs_running=max(8, 4 * live), registries=list(RIG_REGISTRIES),
                     max_env_lifetime_sec=min(phase["max_env_lifetime_sec"], lifetime_sec))
    return dump_toml(policy)


def policy_queue_timeout(base: Path = POLICY) -> str | int:
    """The committed policy's Daytona ``queue_timeout`` (the harness default "auto" when absent)."""
    host = tomllib.loads(Path(base).read_text())["environments"]["host"]
    return (host.get("daytona") or {}).get("queue_timeout", "auto")


def resolve(policy_path: Path):
    """(task, policy, grant) through the harness's own functions."""
    harness_importable()
    from rsi_harness.runtime.sandbox_policy import (
        load_sandbox_policy,
        parse_sandbox_task,
        resolve_env_grant,
        validate_cluster_sandbox,
    )

    task = parse_sandbox_task(TASK_SANDBOX)
    policy = load_sandbox_policy(Path(policy_path))
    grant = resolve_env_grant(task, policy, {}, 1, 1)
    validate_cluster_sandbox(task, grant, multi_node=False)
    return task, policy, grant


def endpoint_env(endpoint) -> dict[str, str]:
    directory = Path(endpoint.directory)
    return {"RSI_SANDBOX_SOCKET": str(directory / "s"),
            "RSI_SANDBOX_TOKEN": endpoint.environment["RSI_SANDBOX_TOKEN"],
            "RSI_SANDBOX_PYTHONPATH": str(directory / "py")}


def new_run_id() -> str:
    return "d153-rig-" + time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) + "-" + secrets.token_hex(3)


def stamp() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def write_private(path: Path, text: str) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


class Rig:
    """One run of the bundled broker over Daytona (see the module).

    ``client_factory`` maps (credentials, the backend's table) to its client
    (default the harness's Daytona client); ``remote_client`` maps a lease's
    table to the client recovery uses (default the harness's). Tests pass
    the harness's own fake."""

    # Where the endpoint's short socket directory goes (None: the host's TMPDIR).
    scratch_parent: str | None = "/tmp"
    differences: list[str] = RIG_DIFFERENCES

    def __init__(self, run_root: Path, *, run_id: str | None = None, phase: str = "work",
                 round_id: str = "rig", live: int = 2, lifetime_sec: int = 1800, deadline_sec: float = 3600.0,
                 key_file: str | None = None, task_id: str = "d153-rig",
                 client_factory: Callable[[tuple[str, ...], Any], Any] | None = None,
                 remote_client: Callable[[Any], Any] | None = None) -> None:
        if phase not in ("work", "judge"):
            raise RigError(f"phase {phase!r}")
        self.run_root = Path(run_root)
        self.run_id = run_id or new_run_id()
        self.phase, self.round_id = phase, round_id
        self.live, self.lifetime_sec, self.deadline_sec = live, lifetime_sec, deadline_sec
        self.key_file = key_file or os.environ.get(KEY_FILE_ENV) or ""
        self.check_key()
        self.task_id = task_id
        self.client_factory, self.remote_client = client_factory, remote_client
        self.run_dir = self.run_root / self.run_id
        self.lease_dir = self.run_dir / "leases"
        self.ledger_path = self.lease_dir / f"{self.run_id}.sandboxes.jsonl"
        self.env: dict[str, str] = {}
        self.errors: list[str] = []
        self._lock_cm = None
        self._scratch: Path | None = None
        self.lifecycle = None

    def check_key(self) -> None:
        if not self.key_file:
            raise RigError(f"no Daytona key file: set {KEY_FILE_ENV}")

    def policy(self) -> str:
        """The rig's policy text (the committed Daytona policy at the rig's caps)."""
        return policy_text(self.key_file, live=self.live, lifetime_sec=self.lifetime_sec)

    # -- start -----------------------------------------------------------------

    def start(self) -> dict[str, str]:
        harness_importable()
        from rsi_harness.cluster.bluevela.sandbox import ClusterSandbox
        from rsi_harness.runtime.recovery import LeaseStore, ResourceLease

        self.run_dir.mkdir(parents=True, exist_ok=False)
        os.chmod(self.run_dir, 0o700)
        policy_path = self.run_dir / "policy.toml"
        write_private(policy_path, self.policy())
        _task, _policy, grant = resolve(policy_path)
        store = LeaseStore(self.lease_dir)
        authority = threading.RLock()
        self._lock_cm = store.lock(self.run_id)
        self._lock_cm.__enter__()
        lease_box = {"lease": ResourceLease(run_id=self.run_id, task_id=self.task_id, coordinator_pid=os.getpid(),
                                            coordinator_started_at=time.time(), phase="preparing")}
        store.write(lease_box["lease"])

        def mutate(transform):
            with authority:
                updated = transform(lease_box["lease"])
                if updated is not lease_box["lease"]:
                    store.write(updated)
                    lease_box["lease"] = updated
                return lease_box["lease"]

        # A short socket path under the host's temporary directory, without
        # symbolic links (the server opens each component without following one).
        self._scratch = Path(tempfile.mkdtemp(prefix="d153rig-", dir=self.scratch_parent)).resolve()
        plan = SimpleNamespace(sandbox=grant, task=SimpleNamespace(task_id=self.task_id),
                               paths=SimpleNamespace(root=self.run_dir))
        cluster = ClusterSandbox(plan, self.run_id, self._scratch / "sb", client_factory=self.client_factory)
        self.lifecycle = lifecycle = cluster.lifecycle
        cluster.bind(mutate)
        deadline = time.monotonic() + self.deadline_sec
        lifecycle.activate_work(deadline)
        if self.phase == "judge":
            lifecycle.freeze_work()
            endpoint = lifecycle.prepare_judge(self.round_id)
            lifecycle.activate_judge(deadline)
        else:
            endpoint = lifecycle.prepare_work()
        if endpoint is None:
            raise RigError(f"the grant has no {self.phase} phase")
        self.env = endpoint_env(endpoint)
        write_private(self.run_dir / "endpoint.env", "".join(f"export {k}={v}\n" for k, v in self.env.items()))
        settings = grant.environments.host.remote
        info = {"run_id": self.run_id, "phase": self.phase, "round": self.round_id if self.phase == "judge" else None,
                "started_utc": stamp(), "pid": os.getpid(), "live_per_phase": self.live,
                "lifetime_sec": self.lifetime_sec, "template_prefix": settings.template_prefix,
                "shape": list(SHAPE), "ledger": str(self.ledger_path), "differences": list(self.differences)}
        (self.run_dir / "rig.json").write_text(json.dumps(info, indent=1, sort_keys=True) + "\n")
        return dict(self.env)

    # -- close -----------------------------------------------------------------

    def open_ledger_entries(self) -> list[dict]:
        harness_importable()
        from rsi_harness.runtime.sandbox_remote_ledger import SandboxLedger

        if not self.ledger_path.exists():
            return []
        return [{"name": e.name, "id": e.sandbox_id, "metadata": e.metadata}
                for e in SandboxLedger(self.ledger_path, self.run_id).open_entries()]

    def close(self) -> dict:
        harness_importable()
        from rsi_harness.cluster.bluevela.sandbox import recover_cluster_sandboxes

        started = time.monotonic()
        lifecycle = self.lifecycle
        if lifecycle is not None:
            for step in (("close_judge",) if self.phase == "judge" else ()) + ("close", "release_resources"):
                try:
                    getattr(lifecycle, step)()
                except BaseException as error:  # noqa: BLE001 (recorded; the rest still closes)
                    self.errors.append(f"{step}: {type(error).__name__}: {str(error)[:300]}")
        if self._lock_cm is not None:
            self._lock_cm.__exit__(None, None, None)
            self._lock_cm = None
        proof: dict[str, Any] = {"run_id": self.run_id, "close_sec": round(time.monotonic() - started, 2),
                                 "errors": list(self.errors)}
        try:
            proof["recovered"] = list(recover_cluster_sandboxes(self.run_root, self.run_id,
                                                                remote_client=self.remote_client))
        except Exception as error:  # noqa: BLE001
            proof["recover_error"] = f"{type(error).__name__}: {str(error)[:300]}"
        proof["ledger_open"] = self.open_ledger_entries()
        proof["clean"] = not self.errors and "recover_error" not in proof and not proof["ledger_open"]
        proof["finished_utc"] = stamp()
        (self.run_dir / "cleanup.json").write_text(json.dumps(proof, indent=1, sort_keys=True) + "\n")
        (self.run_dir / "endpoint.env").unlink(missing_ok=True)
        if self._scratch is not None:
            shutil.rmtree(self._scratch, ignore_errors=True)
            self._scratch = None
        return proof

    def __enter__(self) -> Rig:
        try:
            self.start()
        except BaseException:
            self.close()
            raise
        return self

    def __exit__(self, *exc) -> None:
        self.close()


def serve(args: argparse.Namespace) -> int:
    rig = Rig(args.run_root, run_id=args.run_id, phase=args.phase, round_id=args.round, live=args.live,
              lifetime_sec=args.lifetime_sec, deadline_sec=args.deadline_sec)
    return serve_rig(rig, args.deadline_sec)


def serve_rig(rig: Rig, deadline_sec: float) -> int:
    """Start ``rig``, wait for a signal, a ``stop`` file or the deadline, then close it (see the module)."""
    stop = threading.Event()
    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, lambda *_: stop.set())
    try:
        rig.start()
        (rig.run_dir / "ready").write_text(stamp() + "\n")
        print(json.dumps({"run_id": rig.run_id, "ready": True, "endpoint_env": str(rig.run_dir / "endpoint.env")}),
              flush=True)
        deadline = time.monotonic() + deadline_sec
        while not stop.is_set() and not (rig.run_dir / "stop").exists() and time.monotonic() < deadline:
            stop.wait(1.0)
    except BaseException as error:  # noqa: BLE001 (recorded, then closed)
        rig.errors.append(f"{type(error).__name__}: {str(error)[:300]}")
    proof = rig.close()
    print(json.dumps({k: proof[k] for k in ("run_id", "clean", "errors", "ledger_open")}, default=str), flush=True)
    return 0 if proof["clean"] else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="mode", required=True)
    run = sub.add_parser("serve")
    run.add_argument("--run-root", type=Path, required=True)
    run.add_argument("--run-id")
    run.add_argument("--phase", choices=("work", "judge"), default="work")
    run.add_argument("--round", default="rig")
    run.add_argument("--live", type=int, default=2)
    run.add_argument("--lifetime-sec", type=int, default=1800)
    run.add_argument("--deadline-sec", type=float, default=3600.0)
    args = parser.parse_args(argv)
    try:
        return serve(args)
    except RigError as error:
        print(f"daytona_rig: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
