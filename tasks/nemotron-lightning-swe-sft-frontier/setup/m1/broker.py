#!/usr/bin/env python3
"""The M1 rig broker: the bundled RSI-Harness's own sandbox broker, E2B env
runtime and sandbox server, wired as the cluster Engine wires them, inside a
CPU only Slurm job, as the job user.

Production path this follows (RSI-Harness 6ff60ae, where the rig ran; unchanged
at 4e59f4e, at b30cbe3, at e9fae36 and at the bundled ede1e7c except that the lease is schema 7 and the
env runtime is the shared remote one; the run sandbox ledger (since b30cbe3) binds only
to a client that keeps one, which E2B's does not; since ede1e7c an E2B create refused for
capacity is typed as ProviderCapacityError once a listing proves no sandbox was made):

* grant: ``resolve_env_grant(task, policy, {}, 1, 1)`` and
  ``validate_cluster_sandbox(task, grant, multi_node=False)``
  (``cluster/bluevela/adapter.py:_sandbox_grant``), here through
  ``rig_policy.resolve``;
* run lease: a ``ResourceLease`` written to a ``LeaseStore`` under the run's
  lock, mutated as ``RunCoordinator.run`` mutates it
  (``runtime/coordinator.py:972-981,1325-1340``);
* ``on_lease_ready``: ``ClusterSandbox.bind`` (``cluster/bluevela/sandbox.py``),
  which reads the key once, journals where the sandboxes are, builds
  ``e2b_env_runtime`` and ``SandboxBroker(grant, None, ...)``, configures
  ``SandboxLifecycle`` (request slots from the policy) and opens Work's
  ``SandboxServer`` endpoint;
* a Judge round in the Engine's order: ``activate_work``, ``freeze_work``,
  ``prepare_judge(round_id)``, ``activate_judge``; at the end
  ``close_judge`` and ``close``;
* after the lease lock is released: ``recover_cluster_sandboxes`` (what
  ``rsi-harness recover --cluster`` runs) and a listing of the run's
  sandboxes by metadata, which must be empty.

Where the rig differs from production, and why, is listed in
``RIG_DIFFERENCES`` and written to ``broker.json``.

The endpoint's environment (socket path, bearer credential, the stdlib
client modules) is written to ``endpoint.json`` and ``endpoint.env`` (mode
0600) in the run directory; clients then use only the public client API
(``rsi_sandbox_client.SandboxClient``). The E2B key is never printed, copied
or logged: only the broker's E2B client holds it.
"""

from __future__ import annotations

import argparse
import os
import secrets
import signal
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent))

from common import load_site, log, require, stamp, write_json  # noqa: E402

RIG_DIFFERENCES = [
    "No RunCoordinator, Work container, agent or Judge container: the rig "
    "creates the run lease itself (same ResourceLease fields and the same "
    "mutate under the run lock) and calls on_lease_ready (ClusterSandbox.bind) "
    "directly, because the rig serves sandbox clients only.",
    "Endpoint clients are processes of the same Slurm job, not Apptainer Work "
    "or Judge containers: RSI_SANDBOX_SOCKET and RSI_SANDBOX_PYTHONPATH name "
    "the endpoint directory on node local scratch instead of its read only "
    "bind at /run/rsi-harness/sandbox; they run with PYTHONDONTWRITEBYTECODE "
    "so the endpoint's py directory stays as read only use would leave it.",
    "Deadlines are the rig's (job time based) instead of the coordinator's "
    "Work and verifier deadlines.",
    "Live counts are at most 4 sandboxes per phase (shared E2B account rule); "
    "shapes, networks, output and byte limits are the d153 values.",
    "One Judge round (round id given on the command line) is opened after "
    "freezing an empty Work session; production opens one per submission.",
    "The job holds one GPU slice when the partition demands it; the rig "
    "clears CUDA_VISIBLE_DEVICES and never uses it.",
    "Cleanup proof runs recover_cluster_sandboxes in the same process after "
    "the lease lock is released, then lists the run's sandboxes by metadata; "
    "production runs recover from the CLI after the job ends.",
]


def _endpoint_env(endpoint) -> dict[str, str]:
    directory = Path(endpoint.directory)
    return {
        "RSI_SANDBOX_SOCKET": str(directory / "s"),
        "RSI_SANDBOX_TOKEN": endpoint.environment["RSI_SANDBOX_TOKEN"],
        "RSI_SANDBOX_PYTHONPATH": str(directory / "py"),
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--runs-root", required=True, help="parent of run directories")
    parser.add_argument("--run-id", default=None)
    parser.add_argument("--phase", choices=("judge", "work"), default="judge")
    parser.add_argument("--round", default="m1")
    parser.add_argument("--deadline-sec", type=float, default=6600.0)
    parser.add_argument("--slots", default="64,256,512",
                        help="request_slots_active,request_slots_queued,waiters")
    parser.add_argument("--max-jobs", type=int, default=4)
    parser.add_argument("--task-id", default="d153-m1")
    args = parser.parse_args(argv)

    site = load_site()
    require(site, "RSI_E2B_KEY_FILE")
    os.environ.pop("CUDA_VISIBLE_DEVICES", None)
    os.environ["CUDA_VISIBLE_DEVICES"] = ""

    from rsi_harness.cluster.bluevela.sandbox import (
        ClusterSandbox,
        recover_cluster_sandboxes,
    )
    from rsi_harness.runtime.recovery import LeaseStore, ResourceLease
    from rsi_harness.runtime.sandbox_e2b import e2b_client, read_api_key, run_metadata

    from rig_policy import resolve

    run_id = args.run_id or (
        "m1-" + time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) + "-" + secrets.token_hex(3)
    )
    run_dir = Path(args.runs_root) / run_id
    run_dir.mkdir(parents=True, exist_ok=False)
    os.chmod(run_dir, 0o700)
    slots = tuple(int(x) for x in args.slots.split(","))
    task, policy, grant = resolve(
        site, run_dir / "policy.toml", slots=slots, max_jobs_running=args.max_jobs
    )
    settings = grant.environments.host.e2b
    info = {
        "run_id": run_id,
        "phase": args.phase,
        "round": args.round if args.phase == "judge" else None,
        "started": stamp(),
        "pid": os.getpid(),
        "host": os.uname().nodename,
        "slurm_job": os.environ.get("SLURM_JOB_ID"),
        "grant": {
            "reserved_cpus": grant.reserved_cpus,
            "reserved_memory_mb": grant.reserved_memory_mb,
            "judge": grant.environments.judge.model_dump(mode="json") if grant.environments.judge else None,
            "work": grant.environments.work.model_dump(mode="json") if grant.environments.work else None,
            "host": {
                key: value
                for key, value in grant.environments.host.model_dump(mode="json").items()
                if key != "e2b"
            },
            "template_prefix": settings.template_prefix,
            "max_sandbox_hours": settings.max_sandbox_hours,
        },
        "differences": RIG_DIFFERENCES,
    }
    write_json(run_dir / "broker.json", info)

    store = LeaseStore(run_dir / "leases")
    authority = threading.RLock()
    stop = threading.Event()

    def on_signal(signum, _frame):
        log(f"broker: signal {signum}, stopping")
        stop.set()

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)

    node_tmp = Path(site.get("D153_M1_NODE_TMP") or "/tmp")
    sandbox_root = node_tmp / f"d153m1-{secrets.token_hex(3)}" / "sb"
    sandbox_root.parent.mkdir(mode=0o700)
    (sandbox_root.parent / "broker.pid").write_text(str(os.getpid()))
    errors: list[str] = []
    with store.lock(run_id):
        lease_box = {"lease": ResourceLease(
            run_id=run_id,
            task_id=args.task_id,
            coordinator_pid=os.getpid(),
            coordinator_started_at=time.time(),
            phase="preparing",
        )}
        store.write(lease_box["lease"])

        def mutate(transform):
            with authority:
                updated = transform(lease_box["lease"])
                if updated is not lease_box["lease"]:
                    store.write(updated)
                    lease_box["lease"] = updated
                return lease_box["lease"]

        plan = SimpleNamespace(sandbox=grant, task=SimpleNamespace(task_id=args.task_id))
        cluster = ClusterSandbox(plan, run_id, sandbox_root)
        lifecycle = cluster.lifecycle
        try:
            work_dir = cluster.bind(mutate)
            deadline = time.monotonic() + args.deadline_sec
            lifecycle.activate_work(deadline)
            if args.phase == "judge":
                lifecycle.freeze_work()
                endpoint = lifecycle.prepare_judge(args.round)
                lifecycle.activate_judge(deadline)
            else:
                endpoint = lifecycle.prepare_work()
            if endpoint is None:
                raise SystemExit(f"the grant has no {args.phase} phase")
            env = _endpoint_env(endpoint)
            write_json(run_dir / "endpoint.json", {"phase": args.phase, **env}, mode=0o600)
            text = "".join(f"export {k}={v}\n" for k, v in env.items())
            (run_dir / "endpoint.env.tmp").write_text(text)
            os.chmod(run_dir / "endpoint.env.tmp", 0o600)
            os.replace(run_dir / "endpoint.env.tmp", run_dir / "endpoint.env")
            log(f"broker ready: run {run_id}, phase {args.phase}, work endpoint {work_dir is not None}")
            (run_dir / "ready").write_text(stamp() + "\n")
            while not stop.is_set():
                if (run_dir / "stop").exists():
                    log("broker: stop file seen")
                    break
                if time.monotonic() > deadline:
                    log("broker: deadline reached")
                    break
                stop.wait(1.0)
        except BaseException as error:  # noqa: BLE001 (recorded, then closed below)
            errors.append(f"{type(error).__name__}: {error}")
            log(f"broker error: {errors[-1]}")
        finally:
            close_started = time.monotonic()
            try:
                if args.phase == "judge":
                    lifecycle.close_judge()
                lifecycle.close()
            except BaseException as error:  # noqa: BLE001
                errors.append(f"close: {type(error).__name__}: {error}")
                log(f"broker close error: {errors[-1]}")
            try:
                lifecycle.release_resources()
            except BaseException as error:  # noqa: BLE001
                errors.append(f"release: {type(error).__name__}: {error}")
            close_sec = time.monotonic() - close_started
    # The lease lock is released: recover as `rsi-harness recover --cluster`.
    proof: dict = {"run_id": run_id, "close_sec": round(close_sec, 2), "errors": errors}
    try:
        proof["recovered"] = list(recover_cluster_sandboxes(Path(args.runs_root), run_id))
    except Exception as error:  # noqa: BLE001
        proof["recover_error"] = f"{type(error).__name__}: {error}"
    try:
        client = e2b_client(settings, read_api_key(settings))
        try:
            proof["listed_after_close"] = client.list(run_metadata(run_id))
        finally:
            client.close()
    except Exception as error:  # noqa: BLE001
        proof["list_error"] = f"{type(error).__name__}: {error}"
    proof["clean"] = (
        not errors
        and proof.get("listed_after_close") == []
        and "list_error" not in proof
    )
    lease = store.read(run_id)
    proof["lease_envs"] = [
        {"env_id": env.env_id, "state": env.state} for env in (lease.sandbox_envs if lease else ())
    ]
    proof["lease_images"] = [
        {"handle": image.handle, "state": image.state} for image in (lease.sandbox_images if lease else ())
    ]
    proof["finished"] = stamp()
    write_json(run_dir / "cleanup.json", proof)
    for name in ("endpoint.json", "endpoint.env"):
        (run_dir / name).unlink(missing_ok=True)
    try:
        (sandbox_root.parent / "broker.pid").unlink(missing_ok=True)
        sandbox_root.parent.rmdir()
    except OSError:
        pass
    log(f"broker done: clean={proof['clean']} listed={proof.get('listed_after_close')}")
    return 0 if proof["clean"] else 1


if __name__ == "__main__":
    sys.exit(main())
