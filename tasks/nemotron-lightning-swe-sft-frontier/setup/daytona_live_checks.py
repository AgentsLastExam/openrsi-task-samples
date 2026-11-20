#!/usr/bin/env python3
"""Live checks of the organization's Daytona key and of the bundled
RSI-Harness's Daytona cleanup (WP-v3-7 of V3_PLAN.md), from the operator
host. Each check writes one JSON report (``--report``) with a top level
``ok``, the sandbox ids, outcomes, seconds and ledger excerpts, which
``setup/gate_record.py`` takes as evidence.

* ``keymode``: one tracked sandbox (the tools' ``daytona_ops``, labels
  ``d153_tool=keymode`` and the check's id); a listing by those labels must
  find it, its cleanup must be ``deleted``, and a later get must find
  nothing. Records the delete latency. Fails on a key that cannot delete or
  list (the stop path then still ends the sandbox).
* ``kill``: a broker env through ``daytona_rig`` (network none); its destroy
  must end in the run ledger as ``deleted`` and a read must find nothing.
  Then a second env with the client's ``_no_delete`` forced (the stop path
  of ``sandbox_daytona.py``, which production no longer reaches with a key
  that deletes) must end as ``stopped`` within 330 s. Reports
  ``kill_delete`` and ``kill_forced_stop``.
* ``template``: ``build_template`` of a small image with the run ledger
  bound: the ledger must hold a create with ``rsi_role`` ``template-build``
  and an end, and a read by the build sandbox's name must find nothing;
  again with ``_no_delete`` forced (end ``stopped``).
* ``recover``: a child process runs the rig and SIGKILLs itself, once while
  the unlabelled template build sandbox is up (just before its removal) and,
  in a second run, after creating two envs (network none and public). After
  each, ``recover_cluster_sandboxes`` (what ``rsi-harness recover
  --cluster`` runs) must return the run, end every ledger entry, and leave
  nothing a read by id or name finds; the second run's recovery has the
  client's listing patched to return nothing, so only the ledger finds the
  sandboxes (a key that cannot list).
* ``capacity``: fills the organization with tracked sandboxes until a
  create is refused, and checks that the harness types a broker create's
  refusal there as ``quota`` ``provider_capacity``
  (``capacity_provider_capacity``), then that the d153 client's create with
  ``wait_quota`` succeeds once one filler is released 60 s later
  (``capacity_wait_d153nel``, within 900 s); every filler must end
  ``deleted``. It needs the organization otherwise idle and clean
  (``--org-idle``, refused while ``daytona_reap.py count`` sees any other
  sandbox) and the owner's go: run it only then.
* ``fit``: an env of ``--image`` through the rig, the given layer archives
  unpacked at ``/``, then ``df -B1 /``; passes when at least ``--min-free``
  bytes stay free on the 10 GiB disk.
* ``cpu``: an env through the rig reads ``cpu.max``, ``nproc`` and the
  online CPU count; passes when the cgroup limit is the shape's 4 vCPU.

Queue timeout: the organization refuses every create that asks for a
``queue_timeout`` with 403 "Queue timeout is not enabled for this
organization" (MEASURED 2026-11-04). The bundled harness (``ede1e7c``, its
pull request 48) takes the policy's ``queue_timeout``, and the committed
policy sets ``"off"``: the rig's broker and the ``template`` check's client
use that setting, so no create asks for one and no check needs a deviation
(the in process ``--omit-queue-timeout`` of the harness pin ``b30cbe3`` is
gone). Every report records the setting it ran with (``queue_timeout``).

Every sandbox a check makes carries the check's labels (the broker's
``rsi_run_id`` labels for envs) or, for an unlabelled template build
sandbox, the run ledger's metadata and the ``d153-`` name prefix; every one
is ended before the check returns, and a check never touches a sandbox it
did not make. The key is read only from ``D153_DAYTONA_KEY_FILE``; it is
never printed. Run it with the harness venv (the ``daytona`` extra).

  python setup/daytona_live_checks.py keymode|kill|template|recover|capacity|fit|cpu --work DIR
                                      [--report FILE] [--image REF] ...

Exit status: 0 the check passed; 1 it did not; 2 bad input.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import secrets
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

import daytona_ops  # noqa: E402
import daytona_rig  # noqa: E402
from daytona_ledger import DELETED, Ledger  # noqa: E402

TASK_ROOT = Path(__file__).resolve().parents[1]
TOOLS = TASK_ROOT / "environment" / "tools"
# A small public image, pinned by its index digest (linux/amd64 resolved by Daytona).
SMALL_IMAGE = "mirror.gcr.io/library/python@sha256:b18b261e1b4974b4f321451ad5251ded85abb22c2b8b262da527dda1d031ab30"
KEYMODE_SHAPE = (1, 1, 3)
TTL_MINUTES = 15
FORCED_STOP_BOUND_SEC = 330.0
USD_PER_VCPU_S = 0.000014
USD_PER_GIB_S = 0.0000045
CHILD = "_recover-child"
class CheckError(RuntimeError):
    pass


def stamp() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def usd(seconds: float, shape: tuple[int, int, int]) -> float:
    """List price of a sandbox of ``shape`` (vCPU, GiB, GiB) for ``seconds`` (INFERRED prices, disk not priced)."""
    return round(seconds * (shape[0] * USD_PER_VCPU_S + shape[1] * USD_PER_GIB_S), 4)


def report_base(check: str, check_id: str) -> dict:
    return {"check": check, "check_id": check_id, "host": socket.gethostname().split(".")[0],
            "measured_utc": stamp(), "queue_timeout": daytona_rig.policy_queue_timeout(), "ok": False}


def ledger_records(path: Path) -> list[dict]:
    if not Path(path).exists():
        return []
    out = []
    for line in Path(path).read_text().splitlines():
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict):
            out.append(record)
    return out


def ops_client(key_file: str | None = None) -> daytona_ops.SdkDaytonaOps:
    return daytona_ops.real_ops(key_file, daytona_ops.DEFAULT_TARGET, None)


# -- keymode ------------------------------------------------------------------------------------------------------


def check_keymode(client, ledger: Ledger | None, *, image: str = SMALL_IMAGE, check_id: str | None = None,
                  clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep) -> dict:
    check_id = check_id or "keymode-" + secrets.token_hex(4)
    report = report_base("keymode", check_id)
    labels = {"d153_tool": "keymode", "d153_check": check_id}
    name = f"d153-keymode-{secrets.token_hex(4)}"
    started = clock()
    box = daytona_ops.create_tracked(client, ledger, name=name, image=image, shape=KEYMODE_SHAPE, labels=labels,
                                     ttl_minutes=TTL_MINUTES, timeout=600, source="daytona_live_checks")
    report.update(sandbox_id=box.id, name=name, image=image, shape=list(KEYMODE_SHAPE), labels=labels,
                  create_sec=round(clock() - started, 2))
    try:
        report["listed"], report["listings"], report["listed_after_sec"] = daytona_ops.listed_within(
            client, labels, box.id, sleep=sleep, clock=clock)
    finally:
        began = clock()
        report["cleanup"] = daytona_ops.cleanup(client, box, ledger)
        report["cleanup_sec"] = round(clock() - began, 2)
        # the delete latency: until a read finds nothing (a deleted sandbox reads "destroying" first)
        report["reads_after"], report["gone_after_sec"] = wait_gone(client, box.id, clock=clock, sleep=sleep)
    report["read_after"] = report["reads_after"][-1] if report["reads_after"] else None
    report["key_mode"] = {"delete": report["cleanup"] == "deleted", "list": report["listed"]}
    report["lifetime_sec"] = round(clock() - began, 2) + report["create_sec"]
    report["usd"] = usd(report["lifetime_sec"], KEYMODE_SHAPE)
    report["ok"] = report["key_mode"] == {"delete": True, "list": True} and report["read_after"] is None
    report["summary"] = (f"cleanup {report['cleanup']} in {report['cleanup_sec']} s, gone to a read after "
                         f"{report['gone_after_sec']} s, listed {report['listed']}")
    return report


def wait_gone(client, sandbox_id: str, *, bound: float = 120.0, clock: Callable[[], float] = time.monotonic,
              sleep: Callable[[float], None] = time.sleep) -> tuple[list[str | None], float | None]:
    """Reads of a sandbox until one finds nothing (or ``destroyed``): (the states read, seconds until gone)."""
    began, states = clock(), []
    while True:
        box = client.get(sandbox_id)
        state = None if box is None or box.state == "destroyed" else box.state
        states.append(state)
        if state is None:
            return states, round(clock() - began, 2)
        if clock() - began > bound:
            return states, None
        sleep(1.0)


# -- the rig helpers --------------------------------------------------------------------------------------------


class Clients:
    """The rig's client factory keeping the clients it made (to force the stop path)."""

    def __init__(self) -> None:
        self.made: list[Any] = []

    def __call__(self, credentials, settings):
        from rsi_harness.runtime.sandbox_remote import remote_backend

        client = remote_backend("daytona").client(credentials, settings)
        self.made.append(client)
        return client


def broker_for(env: dict[str, str]):
    if str(TOOLS) not in sys.path:
        sys.path.insert(0, str(TOOLS))
    from d153nel import broker as brokermod

    for name, value in env.items():
        os.environ[name] = value
    wire = brokermod.load_client_module(env["RSI_SANDBOX_PYTHONPATH"])
    return brokermod, brokermod.AsyncBroker(wire.SandboxClient(), wire=wire, threads=8)


def env_spec(handle: str, network: str, lifetime_sec: int = 600) -> dict:
    return {"version": 1, "network": network, "lifetime_sec": lifetime_sec, "disk_mb": 10240,
            "services": {"main": {"image": handle, "command": ["sleep", "infinity"], "working_dir": "/",
                                  "user": "root", "cpus": 4, "memory_mb": 8192}}}


async def make_env(broker, handle: str, network: str) -> tuple[str, dict]:
    created = await broker.call("env_create", env_spec(handle, network), wait_quota=True, quota_max_sec=900)
    env_id = created["env_id"]
    # waits inside the env's lifetime (env_spec: 600 s), which the broker requires
    await broker.call("env_start", env_id, 240, wait_quota=True, quota_max_sec=900)
    status = await broker.call("wait_env", env_id, 300)
    return env_id, status


def env_sandbox(rig: daytona_rig.Rig, env_id: str) -> str | None:
    """The sandbox id of an env, from the run ledger (metadata ``rsi_env_id``)."""
    created = {r.get("name"): r.get("id") for r in ledger_records(rig.ledger_path) if r.get("event") == "created"}
    for record in ledger_records(rig.ledger_path):
        if record.get("event") == "create" and (record.get("metadata") or {}).get("rsi_env_id") == env_id:
            return created.get(record.get("name"))
    return None


def end_of(rig: daytona_rig.Rig, sandbox_id: str | None) -> dict | None:
    ends = [r for r in ledger_records(rig.ledger_path) if r.get("event") == "end" and r.get("id") == sandbox_id]
    return ends[-1] if ends else None


# -- kill ---------------------------------------------------------------------------------------------------------


def check_kill(work: Path, ops, *, image: str = SMALL_IMAGE, key_file: str | None = None,
               clock: Callable[[], float] = time.monotonic) -> list[dict]:
    clients = Clients()
    rig = daytona_rig.Rig(work / "runs", run_id="d153-lc-kill-" + secrets.token_hex(3), live=2, lifetime_sec=900,
                          deadline_sec=1800, key_file=key_file, client_factory=clients)
    delete = report_base("kill", "kill_delete")
    forced = report_base("kill", "kill_forced_stop")
    started = clock()
    env = rig.start()
    try:
        brokermod, broker = broker_for(env)

        async def flow():
            try:
                pulled = await broker.pull(image, quota_max_sec=900)
                for report, force in ((delete, False), (forced, True)):
                    env_id, status = await make_env(broker, pulled.handle, "none")
                    sandbox_id = env_sandbox(rig, env_id)
                    report.update(run_id=rig.run_id, env_id=env_id, sandbox_id=sandbox_id,
                                  ready=status.get("state") == "ready")
                    if force:
                        for client in clients.made:
                            client._no_delete = True
                    began = clock()
                    await broker.call("env_destroy", env_id)
                    report["destroy_sec"] = round(clock() - began, 2)
                    report["ledger_end"] = end_of(rig, sandbox_id)
                    reads, report["gone_after_sec"] = wait_gone(ops, sandbox_id or "", clock=clock)
                    report["read_after"] = reads[-1]
            finally:
                broker.close()

        asyncio.run(flow())
    except Exception as error:  # noqa: BLE001 (reported; the rig still closes)
        delete.setdefault("error", f"{type(error).__name__}: {str(error)[:300]}")
    finally:
        proof = rig.close()
    for report, outcome in ((delete, "deleted"), (forced, "stopped")):
        end = report.get("ledger_end") or {}
        report["cleanup_proof"] = {k: proof.get(k) for k in ("clean", "errors", "recovered", "ledger_open")}
        report["ok"] = (bool(report.get("ready")) and end.get("outcome") == outcome
                        and report.get("read_after") is None and "error" not in report
                        and (outcome != "stopped" or report.get("destroy_sec", 1e9) <= FORCED_STOP_BOUND_SEC))
        report["summary"] = (f"env destroy ended {end.get('outcome')} in {report.get('destroy_sec')} s, "
                             f"read after {report.get('read_after')}")
    delete["usd_estimate"] = forced["usd_estimate"] = usd(clock() - started, (4, 8, 10)) * 2
    return [delete, forced]


# -- template -----------------------------------------------------------------------------------------------------


def check_template(work: Path, ops, *, image: str = SMALL_IMAGE, key_file: str | None = None,
                   clock: Callable[[], float] = time.monotonic) -> dict:
    daytona_rig.harness_importable()
    from rsi_harness.runtime.sandbox_contracts import EnvDaytonaHost
    from rsi_harness.runtime.sandbox_daytona import daytona_client
    from rsi_harness.runtime.sandbox_remote import bind_ledger, template_name

    report = report_base("template", "template_build")
    run_id = "d153-lc-template-" + secrets.token_hex(3)
    leases = work / "runs" / run_id / "leases"
    leases.mkdir(parents=True)
    key = key_file or os.environ.get(daytona_rig.KEY_FILE_ENV) or ""
    settings = EnvDaytonaHost(api_key_file=key, target=daytona_ops.DEFAULT_TARGET, template_prefix="d153",
                              queue_timeout=daytona_rig.policy_queue_timeout())
    client = daytona_client(settings)
    rounds = []
    try:
        bind_ledger(client, leases, run_id)
        for force in (False, True):
            client._no_delete = force
            name = template_name("d153", image, (4, 8, 10), client.recipe) + ("-forced" if force else "")
            began = clock()
            client.build_template(name, image, (4, 8, 10), log=lambda line: None)
            rounds.append({"forced_stop": force, "template": name, "seconds": round(clock() - began, 2)})
    except Exception as error:  # noqa: BLE001
        report["error"] = f"{type(error).__name__}: {str(error)[:300]}"
    finally:
        client.close()
    records = ledger_records(leases / f"{run_id}.sandboxes.jsonl")
    builds = [r for r in records if r.get("event") == "create"
              and (r.get("metadata") or {}).get("rsi_role") == "template-build"]
    ids = {r.get("name"): r.get("id") for r in records if r.get("event") == "created"}
    ends = {r.get("id"): r.get("outcome") for r in records if r.get("event") == "end"}
    for item, build in zip(rounds, builds):
        sandbox_id = ids.get(build["name"])
        reads, gone_sec = wait_gone(ops, build["name"], clock=clock)
        item.update(build_sandbox=build["name"], sandbox_id=sandbox_id, end=ends.get(sandbox_id),
                    read_by_name=reads[-1], gone_after_sec=gone_sec)
    report.update(run_id=run_id, image=image, rounds=rounds, ledger=records)
    expected = ["deleted", "stopped"]
    report["ok"] = ("error" not in report and len(rounds) == 2 and len(builds) == 2
                    and [r.get("end") for r in rounds] == expected
                    and all(r.get("read_by_name") is None for r in rounds)
                    and all(b["name"].startswith("d153-") for b in builds))
    report["summary"] = "; ".join(f"build sandbox ended {r.get('end')} (forced stop {r['forced_stop']})"
                                  for r in rounds)
    return report


# -- recover ------------------------------------------------------------------------------------------------------


def recover_child(args: argparse.Namespace) -> int:
    """The rig in a child process that SIGKILLs itself (see the module)."""
    clients = Clients()
    rig = daytona_rig.Rig(args.run_root, run_id=args.run_id, phase="judge", round_id="lc", live=2,
                          lifetime_sec=900, deadline_sec=1800, client_factory=clients)
    env = rig.start()
    if args.stage == "build":
        for client in clients.made:
            original = client._remove

            async def remove(box, *, confirm=True, _original=original):
                if not (getattr(box, "labels", None) or {}).get("rsi_env_id"):
                    (Path(args.run_root) / args.run_id / "killed-during-build").write_text(str(box.id))
                    os.kill(os.getpid(), signal.SIGKILL)
                return await _original(box, confirm=confirm)

            client._remove = remove
    _, broker = broker_for(env)

    async def flow():
        pulled = await broker.pull(args.image, quota_max_sec=900)
        if args.stage == "envs":
            made = [await make_env(broker, pulled.handle, network) for network in ("none", "public")]
            (Path(args.run_root) / args.run_id / "envs-ready").write_text(json.dumps(made, default=str))
            os.kill(os.getpid(), signal.SIGKILL)

    asyncio.run(flow())
    return 3  # not reached: the child dies above


def no_listing(settings):
    """The harness's Daytona client whose provider listing returns nothing."""
    from rsi_harness.runtime.sandbox_daytona import daytona_client

    client = daytona_client(settings)

    async def empty(query):
        return
        yield  # noqa: B901 (an async generator that yields nothing)

    client._sdk.list = empty
    return client


def check_recover(work: Path, ops, *, image: str = SMALL_IMAGE, python: str = sys.executable,
                  timeout: float = 1800.0, clock: Callable[[], float] = time.monotonic) -> dict:
    daytona_rig.harness_importable()
    from rsi_harness.cluster.bluevela.sandbox import recover_cluster_sandboxes
    from rsi_harness.runtime.sandbox_remote_ledger import SandboxLedger

    report = report_base("recover", "recover_ledger_function")
    run_root = work / "runs"
    run_root.mkdir(parents=True, exist_ok=True)
    runs = []
    started = clock()
    for stage, listing in (("build", "as_is"), ("envs", "empty")):
        run_id = f"d153-lc-recover-{stage}-" + secrets.token_hex(3)
        item: dict[str, Any] = {"stage": stage, "listing": listing, "run_id": run_id}
        child = subprocess.run([python, "-B", str(Path(__file__).resolve()), CHILD, "--run-root", str(run_root),
                                "--run-id", run_id, "--stage", stage, "--image", image],
                               capture_output=True, text=True, timeout=timeout, env=dict(os.environ))
        item["child_returncode"] = child.returncode
        item["child_stderr_tail"] = child.stderr[-600:]
        ledger_path = run_root / run_id / "leases" / f"{run_id}.sandboxes.jsonl"
        before = SandboxLedger(ledger_path, run_id).open_entries() if ledger_path.exists() else []
        item["open_before"] = [{"name": e.name, "id": e.sandbox_id, "role": e.metadata.get("rsi_role")}
                               for e in before]
        began = clock()
        try:
            recovered = recover_cluster_sandboxes(run_root, run_id,
                                                  remote_client=no_listing if listing == "empty" else None)
            item["recovered"] = list(recovered)
        except Exception as error:  # noqa: BLE001
            item["recover_error"] = f"{type(error).__name__}: {str(error)[:400]}"
        item["recover_sec"] = round(clock() - began, 2)
        after = SandboxLedger(ledger_path, run_id).open_entries() if ledger_path.exists() else []
        item["open_after"] = [{"name": e.name, "id": e.sandbox_id} for e in after]
        item["ends"] = [r for r in ledger_records(ledger_path) if r.get("event") == "end"]
        item["reads_after"] = {e.sandbox_id or e.name: wait_gone(ops, e.sandbox_id or e.name, clock=clock)[0][-1]
                               for e in before}
        if e_names := [e.name for e in before if e.sandbox_id]:
            item["reads_by_name_after"] = {n: wait_gone(ops, n, clock=clock)[0][-1] for n in e_names}
        item["ok"] = (child.returncode == -signal.SIGKILL and item.get("recovered") == [run_id]
                      and bool(before) and not after
                      and all(v is None for v in item["reads_after"].values())
                      and all(v is None for v in item.get("reads_by_name_after", {}).values())
                      and (stage != "build" or any(e.metadata.get("rsi_role") == "template-build" for e in before))
                      and (stage != "envs" or sum(e.metadata.get("rsi_role") == "sandbox-env" for e in before) == 2))
        runs.append(item)
    report.update(runs=runs, image=image, ok=all(r["ok"] for r in runs),
                  usd_estimate=usd(clock() - started, (4, 8, 10)) * 3)
    report["summary"] = "; ".join(f"{r['stage']}: {len(r['open_before'])} open after SIGKILL, recovered "
                                  f"{r.get('recovered')}, {len(r['open_after'])} open after (listing {r['listing']})"
                                  for r in runs)
    return report


# -- capacity, fit, cpu ---------------------------------------------------------------------------------------------


def check_capacity(work: Path, ops, *, org_idle: bool, image: str = SMALL_IMAGE, key_file: str | None = None,
                   max_fill: int = 70, release_after: float = 60.0, wait_max: float = 900.0,
                   clock: Callable[[], float] = time.monotonic) -> list[dict]:
    """Fill the organization to its quota with tracked sandboxes; then a broker create must be refused as
    ``quota`` ``provider_capacity`` (``capacity_provider_capacity``), and the d153 client's create with
    ``wait_quota`` must succeed once one filler is released ``release_after`` seconds later
    (``capacity_wait_d153nel``, within ``wait_max``). The rig's pull needs one free slot for its template
    build sandbox: one filler is ended for it and the slot is filled again before the refused create."""
    import threading

    import daytona_reap

    refused = report_base("capacity", "capacity_provider_capacity")
    waited = report_base("capacity", "capacity_wait_d153nel")
    if not org_idle:
        raise CheckError("capacity needs --org-idle: the organization otherwise idle and clean, and the owner's go")
    count = daytona_reap.count(ops, None, [])
    if not count["ok"]:
        raise CheckError(f"the organization is not clean ({count['live_sandboxes']} sandboxes, "
                         f"{count['foreign_sandboxes']} foreign): no capacity fill")
    check_id = "capacity-" + secrets.token_hex(4)
    labels = {"d153_tool": "capacity-fill", "d153_check": check_id}
    ledger = Ledger(work / "capacity-ledger.jsonl")
    fill: list = []
    lock = threading.Lock()
    refusal = None
    ended: dict[str, str] = {}

    def filler(name: str):
        return daytona_ops.create_tracked(ops, ledger, name=name, image=image, shape=(4, 8, 10), labels=labels,
                                          ttl_minutes=TTL_MINUTES, timeout=600, source="daytona_live_checks")

    def release() -> None:
        with lock:
            box = fill.pop() if fill else None
        if box is not None:
            ended[box.id] = daytona_ops.cleanup(ops, box, ledger)

    rig = None
    try:
        for n in range(max_fill):
            try:
                fill.append(filler(f"d153-fill-{check_id}-{n}"))
            except daytona_ops.OpsError as error:
                refusal = {"after": n, "class": type(error).__name__, "text": str(error)[:400]}
                break
        if refusal is not None and fill:
            release()  # the slot of the rig's template build sandbox
            rig = daytona_rig.Rig(work / "runs", run_id="d153-lc-capacity-" + secrets.token_hex(3), live=2,
                                  key_file=key_file)
            env = rig.start()
            _, broker = broker_for(env)

            async def flow() -> None:
                made: list[str] = []
                try:
                    pulled = await broker.pull(image, quota_max_sec=600)
                    refill_until = clock() + 120.0
                    while True:  # the build sandbox's slot again (its delete may take a moment to count)
                        try:
                            box = filler(f"d153-fill-{check_id}-refill")
                            break
                        except daytona_ops.OpsError:
                            if clock() > refill_until:
                                raise
                            await asyncio.sleep(5.0)
                    with lock:
                        fill.append(box)
                    try:
                        created = await broker.call("env_create", env_spec(pulled.handle, "none"))
                        made.append(created["env_id"])
                        refused["broker"] = {"refused": False}
                    except Exception as error:  # noqa: BLE001 (the refusal is the measurement)
                        refused["broker"] = {"refused": True, "code": getattr(error, "code", None),
                                             "field": getattr(error, "field", None), "text": str(error)[:400]}
                    timer = threading.Timer(release_after, release)
                    timer.start()
                    began = clock()
                    try:
                        created = await broker.call("env_create", env_spec(pulled.handle, "none"), wait_quota=True,
                                                    quota_max_sec=wait_max)
                        made.append(created["env_id"])
                        waited["broker"] = {"created": True, "seconds": round(clock() - began, 2),
                                            "released_after_sec": release_after}
                    except Exception as error:  # noqa: BLE001
                        waited["broker"] = {"created": False, "seconds": round(clock() - began, 2),
                                            "code": getattr(error, "code", None), "text": str(error)[:400]}
                    finally:
                        timer.join()
                finally:
                    for env_id in made:
                        try:
                            await broker.call("env_destroy", env_id)
                        except Exception as error:  # noqa: BLE001 (the rig's close and recovery end it)
                            refused.setdefault("destroy_errors", []).append(str(error)[:200])
                    broker.close()

            try:
                asyncio.run(flow())
            except Exception as error:  # noqa: BLE001 (reported; everything is still ended below)
                refused["error"] = f"{type(error).__name__}: {str(error)[:300]}"
    finally:
        if rig is not None:
            proof = rig.close()
            refused["rig_cleanup"] = waited["rig_cleanup"] = {k: proof.get(k) for k in ("clean", "errors",
                                                                                        "ledger_open")}
        while fill:
            release()
    clean = bool(ended) and all(outcome == DELETED for outcome in ended.values()) and \
        bool((refused.get("rig_cleanup") or {}).get("clean"))
    for report in (refused, waited):
        report.update(fill_id=check_id, provider_refusal=refusal, fill_cleanup=dict(ended), clean=clean)
    broker_refusal = refused.get("broker") or {}
    refused["ok"] = (refusal is not None and "error" not in refused and broker_refusal.get("code") == "quota"
                     and broker_refusal.get("field") == "provider_capacity" and clean)
    refused["summary"] = f"provider refused after {refusal and refusal['after']} fills; broker {broker_refusal}"
    wait = waited.get("broker") or {}
    waited["ok"] = bool(wait.get("created") and wait.get("seconds", 1e9) < wait_max and refused["ok"])
    waited["summary"] = f"the waiting create {'succeeded' if wait.get('created') else 'failed'} after " \
                        f"{wait.get('seconds')} s (one filler released after {release_after} s)"
    return [refused, waited]


async def _probe_env(work: Path, image: str, key_file: str | None, script: str,
                     layers: list[Path] = ()) -> tuple[Any, dict]:
    """One env of ``image`` through the rig, the layers unpacked at ``/``, then ``script``; an error is recorded
    in the result (``error``) and the rig is closed (its cleanup proof in ``cleanup``) whatever happened."""
    rig = daytona_rig.Rig(work / "runs", run_id="d153-lc-probe-" + secrets.token_hex(3), live=1, key_file=key_file)
    result: dict = {"run_id": rig.run_id}
    try:
        env = rig.start()
        _, broker = broker_for(env)
        try:
            pulled = await broker.pull(image, quota_max_sec=900)
            env_id, status = await make_env(broker, pulled.handle, "none")
            result["ready"] = status.get("state") == "ready"
            for layer in layers:
                with open(layer, "rb") as stream:
                    await broker.put_tar(env_id, "/", stream)
            outcome = await broker.run(env_id, ["sh", "-c", script], timeout_sec=300)
            result.update(exit_code=outcome.exit_code, stdout=outcome.stdout.decode(errors="replace")[-4000:])
            await broker.call("env_destroy", env_id)
        finally:
            broker.close()
    except Exception as error:  # noqa: BLE001 (reported; the rig still closes)
        result["error"] = f"{type(error).__name__}: {str(error)[:300]}"
    finally:
        result["cleanup"] = rig.close()
    return rig, result


def check_fit(work: Path, *, image: str, layers: list[Path], min_free: int, key_file: str | None = None) -> dict:
    report = report_base("fit", "fit_10gib")
    _, result = asyncio.run(_probe_env(work, image, key_file, "df -B1 / | tail -n 1", layers))
    fields = (result.get("stdout") or "").split()
    report.update(image=image, layers=[str(p) for p in layers], probe=result)
    try:
        report["size_bytes"], report["used_bytes"], report["avail_bytes"] = (int(x) for x in fields[1:4])
    except (ValueError, IndexError):
        report["error"] = "no df line"
    report["ok"] = bool(result.get("ready") and "error" not in result and result["cleanup"]["clean"]
                        and report.get("avail_bytes", -1) >= min_free)
    report["summary"] = f"{report.get('avail_bytes')} bytes free after {len(layers)} layers"
    return report


CPU_SCRIPT = ("echo cpu_max=$(cat /sys/fs/cgroup/cpu.max 2>/dev/null || echo none); echo nproc=$(nproc); "
              "echo online=$(getconf _NPROCESSORS_ONLN)")


def check_cpu(work: Path, *, image: str, key_file: str | None = None) -> dict:
    report = report_base("cpu", "cpu_count")
    _, result = asyncio.run(_probe_env(work, image, key_file, CPU_SCRIPT))
    values = dict(line.split("=", 1) for line in (result.get("stdout") or "").splitlines() if "=" in line)
    report.update(image=image, values=values, probe=result)
    quota = values.get("cpu_max", "").split()
    try:
        report["cgroup_cpus"] = int(quota[0]) / int(quota[1])
    except (ValueError, IndexError, ZeroDivisionError):
        report["cgroup_cpus"] = None
    report["ok"] = bool(result.get("ready") and "error" not in result and result["cleanup"]["clean"]
                        and report["cgroup_cpus"] == 4)
    report["summary"] = f"cpu.max {values.get('cpu_max')}, nproc {values.get('nproc')}"
    return report


# -- main ----------------------------------------------------------------------------------------------------------


def write_report(report: dict, path: Path | None) -> None:
    if path is not None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(report, indent=1, sort_keys=True, default=str) + "\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("check", choices=("keymode", "kill", "template", "recover", "capacity", "fit", "cpu", CHILD))
    parser.add_argument("--work", type=Path, help="a scratch directory for run roots and ledgers")
    parser.add_argument("--report", type=Path, help="the report (kill writes <stem>-delete and <stem>-forced-stop, "
                        "capacity <stem>-refused and <stem>-wait)")
    parser.add_argument("--image", default=SMALL_IMAGE)
    parser.add_argument("--key-file")
    parser.add_argument("--layer", type=Path, action="append", default=[], help="fit: a layer archive; repeatable")
    parser.add_argument("--min-free", type=int, default=1 << 30, help="fit: bytes that must stay free")
    parser.add_argument("--org-idle", action="store_true", help="capacity: the organization is idle and clean")
    parser.add_argument("--run-root", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--run-id", help=argparse.SUPPRESS)
    parser.add_argument("--stage", choices=("build", "envs"), help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.check == CHILD:
        return recover_child(args)
    if args.key_file:
        os.environ[daytona_rig.KEY_FILE_ENV] = args.key_file
    try:
        if args.work is None:
            raise CheckError("--work DIR is required")
        args.work.mkdir(parents=True, exist_ok=True)
        ops = ops_client(args.key_file)
        if args.check == "keymode":
            reports = {args.report: check_keymode(ops, Ledger(args.work / "keymode-ledger.jsonl"), image=args.image)}
        elif args.check == "kill":
            delete, forced = check_kill(args.work, ops, image=args.image, key_file=args.key_file)
            stem = args.report.with_suffix("") if args.report else None
            reports = {None if stem is None else stem.with_name(stem.name + "-delete.json"): delete,
                       None if stem is None else stem.with_name(stem.name + "-forced-stop.json"): forced}
        elif args.check == "template":
            reports = {args.report: check_template(args.work, ops, image=args.image, key_file=args.key_file)}
        elif args.check == "recover":
            reports = {args.report: check_recover(args.work, ops, image=args.image)}
        elif args.check == "capacity":
            refused, waited = check_capacity(args.work, ops, org_idle=args.org_idle, image=args.image,
                                             key_file=args.key_file)
            stem = args.report.with_suffix("") if args.report else None
            reports = {None if stem is None else stem.with_name(stem.name + "-refused.json"): refused,
                       None if stem is None else stem.with_name(stem.name + "-wait.json"): waited}
        elif args.check == "fit":
            reports = {args.report: check_fit(args.work, image=args.image, layers=args.layer, min_free=args.min_free,
                                              key_file=args.key_file)}
        else:
            reports = {args.report: check_cpu(args.work, image=args.image, key_file=args.key_file)}
    except (CheckError, daytona_ops.OpsError, daytona_rig.RigError, OSError, ValueError) as error:
        print(f"daytona_live_checks: {error}", file=sys.stderr)
        return 2
    ok = True
    for path, report in reports.items():
        write_report(report, path)
        ok = ok and report["ok"]
        print(json.dumps({k: report.get(k) for k in ("check_id", "ok", "summary")}, sort_keys=True), flush=True)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
