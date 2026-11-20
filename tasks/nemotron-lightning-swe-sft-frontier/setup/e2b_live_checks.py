#!/usr/bin/env python3
"""Live checks of the E2B key and of the bundled RSI-Harness's E2B cleanup
(WP-v3-7 of V3_PLAN.md after the owner's decision of 2026-11-06 to move
every sandbox back to E2B), the E2B counterpart of
``setup/daytona_live_checks.py``. Each check writes one JSON report
(``--report``) with a top level ``ok``, the sandbox ids, outcomes, seconds
and listings, which ``setup/gate_record.py`` takes as evidence.

The E2B team is shared with other work. Every sandbox a check makes carries
the tag ``d153_agent`` (``--agent``) and ``d153_check`` beside the
harness's ``rsi_*`` metadata (the rig's client adds them to every create),
every one is killed before the check returns, the checks list only by their
own metadata, and a template is deleted only when the check built it under
the ``d153-`` prefix and its name is the one the check chose.

* ``keymode``: one tagged sandbox from E2B's public ``base`` template
  (network none); a listing by its tags must find it, a kill must end it
  and a read must then find nothing. Records the latencies.
* ``kill``: a broker env through ``e2b_rig`` (network none); its destroy
  must leave nothing a read by id or a listing by its ``rsi_env_id`` finds
  (``kill_delete``). The bundled E2B client has no stop path and no run
  sandbox ledger: a kill is E2B's kill, and listings find the run's
  sandboxes. The env also reads ``cpu.max``, ``nproc`` and the online CPU
  count (``cpu_count``, a measurement).
* ``template``: ``build_template`` of a small image under a fresh
  ``d153-`` name (the harness's E2B client): the build must leave the
  template ready and no sandbox of the team on it (E2B builds outside the
  team's sandboxes); the check then deletes the template it built and a
  listing must not show it (``template_build``).
* ``recover``: a child process runs the rig in a Judge phase, creates two
  envs (network none and public) and SIGKILLs itself; then
  ``recover_cluster_sandboxes`` (what ``rsi-harness recover --cluster``
  runs) must return the run and leave nothing a read by id or a listing by
  ``rsi_run_id`` finds (``recover_ledger_function``; on E2B the listing is
  the only source, there is no ledger).
* ``egress``: an env of the pinned SWE-bench Verified image
  (``daytona_egress.default_image``) in a Work rig with network none, then
  one in a Judge rig with network public (the positive control), each
  running ``e2b_egress``'s probe, which judges egress by data (E2B's
  network none accepts a TCP connect and then sends nothing, so a connect
  proves nothing there); passes when no attempt of the blocked env got a
  byte back, every probe kind ran, the control read open for every kind,
  and both envs are gone (``egress_block_all``). The raw connect outcomes
  stay in the report.
* ``capacity``: a full team without filling it. The rig's E2B client is
  the harness's own, except that while the check holds the team full its
  SDK's create answers E2B's refusal past the team's concurrent sandbox
  limit (the 429 ``RateLimitException`` the pinned SDK's
  ``handle_api_exception`` makes of E2B's message); listings, kills and
  templates are E2B's. A broker ``env_create`` must then be refused as
  ``quota`` ``provider_capacity`` with nothing of the run listed
  (``capacity_provider_capacity``), and the d153 client's ``env_create``
  with ``wait_quota`` must make a sandbox once the check lets creates
  through ``--release-after`` seconds later (``capacity_wait_d153nel``).
  The operator accepted this form on 2026-11-08 (issue 17): filling the
  shared team to its limit would refuse other users' sandboxes.

The key is read only from the variable ``--key-env`` names (default
``E2B_API_KEY``); it is never printed. Run it with a Python that imports
the bundled harness and its ``e2b`` extra.

  python setup/e2b_live_checks.py keymode|kill|template|recover|egress|capacity --work DIR --agent NAME [--report FILE]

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
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

import daytona_egress  # noqa: E402
import daytona_live_checks as dlc  # noqa: E402
import e2b_egress  # noqa: E402
import e2b_rig  # noqa: E402
import e2b_team  # noqa: E402

SMALL_IMAGE = dlc.SMALL_IMAGE
BASE_TEMPLATE = "base"
CHILD = "_recover-child"
CPU_SCRIPT = dlc.CPU_SCRIPT


class CheckError(RuntimeError):
    pass


def stamp() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def report_base(check: str, check_id: str) -> dict:
    return {"check": check, "check_id": check_id, "host": socket.gethostname().split(".")[0],
            "measured_utc": stamp(), "backend": "e2b", "ok": False}


class Tagging:
    """The rig's client factory: the harness's E2B client whose creates also carry ``tags``."""

    def __init__(self, tags: dict[str, str], inner: Callable[[tuple, Any], Any] | None = None) -> None:
        self.tags, self.inner, self.made = dict(tags), inner, []

    def __call__(self, credentials, settings):
        if self.inner is None:
            from rsi_harness.runtime.sandbox_remote import remote_backend

            client = remote_backend("e2b").client(credentials, settings)
        else:
            client = self.inner(credentials, settings)
        create = client.create

        def tagged(template, *, metadata, **options):
            return create(template, metadata={**dict(metadata), **self.tags}, **options)

        client.create = tagged
        self.made.append(client)
        return client


def wait_gone(read: Callable[[str], Any], sandbox_id: str, *, bound: float = 120.0,
              clock: Callable[[], float] = time.monotonic,
              sleep: Callable[[float], None] = time.sleep) -> tuple[list, float | None]:
    """Reads until one finds nothing: (the states read, seconds until gone or None)."""
    began, states = clock(), []
    while True:
        state = read(sandbox_id)
        states.append(state)
        if state is None:
            return states, round(clock() - began, 2)
        if clock() - began > bound:
            return states, None
        sleep(1.0)


def listed(api, metadata: dict[str, str]) -> list[dict]:
    return [{"id": b.get("sandboxID"), "state": b.get("state"), "metadata": b.get("metadata") or {}}
            for b in e2b_team.list_sandboxes(api, metadata=metadata)
            if all((b.get("metadata") or {}).get(k) == v for k, v in metadata.items())]


def drained(api, metadata: dict[str, str], *, bound: float = 300.0, clock: Callable[[], float] = time.monotonic,
            sleep: Callable[[float], None] = time.sleep) -> tuple[list[str], float | None]:
    """Lists by ``metadata`` until nothing is listed: (the last listing's ids, seconds until empty or None).
    E2B's listing may still show a killed sandbox for a while after a read by id finds nothing (measured
    2026-11-07), as the harness's ``kill_run_sandboxes`` allows for."""
    began = clock()
    while True:
        ids = [b["id"] for b in listed(api, metadata)]
        if not ids:
            return [], round(clock() - began, 2)
        if clock() - began > bound:
            return ids, None
        sleep(5.0)


def api_read(api) -> Callable[[str], str | None]:
    """A read by id over the REST API: the state, or None once E2B finds nothing."""
    def read(sandbox_id: str) -> str | None:
        status, _, data = api.request("GET", f"/sandboxes/{sandbox_id}")
        if status == 404:
            return None
        if status != 200 or not isinstance(data, dict):
            raise CheckError(f"GET /sandboxes/{sandbox_id}: {status}")
        return str(data.get("state"))
    return read


# -- keymode ------------------------------------------------------------------------------------------------------


def check_keymode(sdk, api, key: str, *, agent: str, clock: Callable[[], float] = time.monotonic,
                  sleep: Callable[[float], None] = time.sleep) -> dict:
    check_id = "keymode-" + secrets.token_hex(4)
    report = report_base("keymode", "keymode")
    tags = {"d153_agent": agent, "d153_tool": "keymode", "d153_check": check_id}
    began = clock()
    box = sdk.Sandbox.create(BASE_TEMPLATE, timeout=300, metadata=tags, allow_internet_access=False,
                             api_key=key)
    sandbox_id = box.sandbox_id
    report.update(sandbox_id=sandbox_id, template=BASE_TEMPLATE, tags=tags, create_sec=round(clock() - began, 2))
    try:
        found, waited = [], clock()
        while not found and clock() - waited < 30:
            found = [b for b in listed(api, tags) if b["id"] == sandbox_id]
            if not found:
                sleep(1.0)
        report["listed"], report["listed_after_sec"] = bool(found), round(clock() - waited, 2)
    finally:
        killed = clock()
        report["kill_result"] = bool(sdk.Sandbox.kill(sandbox_id, api_key=key))
        report["kill_sec"] = round(clock() - killed, 2)
        report["reads_after"], report["gone_after_sec"] = wait_gone(api_read(api), sandbox_id, clock=clock,
                                                                    sleep=sleep)
    report["listed_after_kill"] = drained(api, tags, clock=clock, sleep=sleep)[0]
    report["key_mode"] = {"kill": report["kill_result"] and report["reads_after"][-1] is None,
                          "list": report["listed"]}
    report["ok"] = report["key_mode"] == {"kill": True, "list": True} and not report["listed_after_kill"]
    report["summary"] = (f"E2B sandbox {sandbox_id} (template base, network none, tags d153_agent={agent}): "
                         f"listed by its tags {report['listed']} after {report['listed_after_sec']} s, killed in "
                         f"{report['kill_sec']} s, a read found nothing after {report['gone_after_sec']} s, "
                         f"listing after the kill {report['listed_after_kill']}")
    return report


# -- the rig helpers ------------------------------------------------------------------------------------------------


def rig_for(work: Path, agent: str, check_id: str, tag_check: str, *, inner: Callable[[tuple, Any], Any] | None = None,
            **kwargs) -> tuple[e2b_rig.Rig, Tagging]:
    clients = Tagging({"d153_agent": agent, "d153_check": tag_check}, inner)
    run_id = f"d153-e2b-lc-{check_id}-" + secrets.token_hex(3)
    rig = e2b_rig.Rig(work / "runs", run_id=run_id, client_factory=clients, **kwargs)
    return rig, clients


def env_sandbox(api, run_id: str, env_id: str) -> str | None:
    for box in listed(api, {"rsi_run_id": run_id}):
        if box["metadata"].get("rsi_env_id") == env_id:
            return box["id"]
    return None


# -- kill (and the CPU count) ------------------------------------------------------------------------------------


def check_kill(work: Path, api, *, agent: str, image: str = SMALL_IMAGE,
               clock: Callable[[], float] = time.monotonic) -> list[dict]:
    rig, _ = rig_for(work, agent, "kill", "kill", live=2, lifetime_sec=900, deadline_sec=1800)
    report = report_base("kill", "kill_delete")
    cpu = report_base("kill", "cpu_count")
    try:
        env = rig.start()
        _, broker = dlc.broker_for(env)

        async def flow():
            try:
                began = clock()
                pulled = await broker.pull(image, quota_max_sec=900)
                report["pull_sec"], report["template_built"] = round(clock() - began, 2), pulled.built_template
                env_id, status = await dlc.make_env(broker, pulled.handle, "none")
                sandbox_id = env_sandbox(api, rig.run_id, env_id)
                report.update(run_id=rig.run_id, env_id=env_id, sandbox_id=sandbox_id,
                              ready=status.get("state") == "ready")
                outcome = await broker.run(env_id, ["sh", "-c", CPU_SCRIPT], timeout_sec=120)
                cpu["values"] = dict(line.split("=", 1) for line in outcome.stdout.decode(errors="replace")
                                     .splitlines() if "=" in line)
                began = clock()
                await broker.call("env_destroy", env_id)
                report["destroy_sec"] = round(clock() - began, 2)
                reads, report["gone_after_sec"] = wait_gone(api_read(api), sandbox_id or "", clock=clock)
                report["read_after"] = reads[-1]
                report["listed_after"], report["listing_empty_after_sec"] = drained(api, {"rsi_env_id": env_id},
                                                                                    clock=clock)
            finally:
                broker.close()

        asyncio.run(flow())
    except Exception as error:  # noqa: BLE001 (reported; the rig still closes)
        report.setdefault("error", f"{type(error).__name__}: {str(error)[:300]}")
    finally:
        proof = rig.close()
    report["cleanup_proof"] = {k: proof.get(k) for k in ("clean", "errors", "recovered", "recover_error")}
    report["run_left"] = drained(api, {"rsi_run_id": rig.run_id}, clock=clock)[0]
    report["ok"] = bool(report.get("ready") and report.get("sandbox_id") and report.get("read_after") is None
                        and not report.get("listed_after") and "error" not in report and proof.get("clean")
                        and not report["run_left"])
    report["summary"] = (f"run {rig.run_id}: env {report.get('env_id')} (sandbox {report.get('sandbox_id')}, network "
                         f"none, {image.rsplit('/', 1)[-1][:40]}) destroyed in {report.get('destroy_sec')} s; a read "
                         f"by id found {report.get('read_after')} after {report.get('gone_after_sec')} s, a listing "
                         f"by rsi_env_id {report.get('listed_after')}; rig cleanup clean {proof.get('clean')}, "
                         f"run sandboxes left {report['run_left']}")
    values = cpu.get("values") or {}
    quota = str(values.get("cpu_max", "")).split()
    try:
        cpu["cgroup_cpus"] = int(quota[0]) / int(quota[1])
    except (ValueError, IndexError, ZeroDivisionError):
        cpu["cgroup_cpus"] = None
    cpu.update(run_id=rig.run_id, sandbox_id=report.get("sandbox_id"), image=image,
               shape="4 vCPU, 8192 MiB (template_shape)")
    cpu["ok"] = bool(values) and values.get("nproc") == "4"
    cpu["summary"] = (f"cpu.max {values.get('cpu_max')}, nproc {values.get('nproc')}, online "
                      f"{values.get('online')} in a 4 vCPU E2B sandbox (a measurement, not the gate item)")
    return [report, cpu]


# -- template -------------------------------------------------------------------------------------------------------


def check_template(work: Path, api, *, agent: str, image: str = SMALL_IMAGE, key_env: str = e2b_rig.KEY_ENV,
                   clock: Callable[[], float] = time.monotonic) -> dict:
    daytona_rig_harness()
    from rsi_harness.runtime.sandbox_contracts import EnvE2BHost
    from rsi_harness.runtime.sandbox_e2b import e2b_client, template_shape
    from rsi_harness.runtime.sandbox_remote import template_name

    report = report_base("template", "template_build")
    client = e2b_client(EnvE2BHost(api_key_env=key_env, template_prefix="d153"))
    shape = template_shape(4, 8192)
    name = template_name("d153", image, shape, client.recipe) + "-lc" + secrets.token_hex(3)
    before = {t.get("templateID") for t in e2b_team.list_templates(api)}
    report.update(image=image, template=name, shape=list(shape), templates_before=len(before))
    built_id = None
    try:
        began = clock()
        client.build_template(name, image, shape, log=lambda line: None)
        report["build_sec"] = round(clock() - began, 2)
        report["ready"] = client.template_exists(name)
        after = e2b_team.list_templates(api)
        mine = [t for t in after if name in (t.get("aliases") or [])
                or any(str(n).rpartition("/")[2] == name for n in t.get("names") or [])]
        report["templates_after_build"] = len(after)
        if len(mine) == 1:
            built_id = mine[0].get("templateID")
            report["template_id"] = built_id
            report["build_status"] = mine[0].get("buildStatus")
            boxes = [b for b in e2b_team.list_sandboxes(api) if b.get("templateID") == built_id]
            report["sandboxes_on_template"] = [b.get("sandboxID") for b in boxes]
        else:
            report["error"] = f"{len(mine)} templates named {name}"
    except Exception as error:  # noqa: BLE001
        report["error"] = f"{type(error).__name__}: {str(error)[:300]}"
    finally:
        client.close()
        if built_id and name.startswith("d153-"):
            status, _, _ = api.request("DELETE", f"/templates/{built_id}")
            report["delete_status"] = status
            remaining = [t for t in e2b_team.list_templates(api) if t.get("templateID") == built_id]
            report["template_left"] = bool(remaining)
    report["ok"] = bool("error" not in report and report.get("ready") and report.get("build_status") == "ready"
                        and report.get("sandboxes_on_template") == [] and report.get("template_left") is False)
    report["summary"] = (f"template {name} ({report.get('template_id')}) of {image.rsplit('/', 1)[-1][:40]} built in "
                         f"{report.get('build_sec')} s, ready {report.get('ready')}, team sandboxes on it "
                         f"{report.get('sandboxes_on_template')}; deleted by the check (HTTP "
                         f"{report.get('delete_status')}), left {report.get('template_left')}; team templates "
                         f"{report['templates_before']} before")
    return report


def daytona_rig_harness() -> None:
    e2b_rig.daytona_rig.harness_importable()


# -- recover ----------------------------------------------------------------------------------------------------------


def recover_child(args: argparse.Namespace) -> int:
    """The rig in a child process that SIGKILLs itself once two envs are ready (see the module)."""
    clients = Tagging({"d153_agent": args.agent, "d153_check": "recover"})
    rig = e2b_rig.Rig(args.run_root, run_id=args.run_id, phase="judge", round_id="lc", live=2,
                      lifetime_sec=900, deadline_sec=1800, client_factory=clients)
    env = rig.start()
    _, broker = dlc.broker_for(env)

    async def flow():
        pulled = await broker.pull(args.image, quota_max_sec=900)
        made = [await dlc.make_env(broker, pulled.handle, network) for network in ("none", "public")]
        (Path(args.run_root) / args.run_id / "envs-ready").write_text(json.dumps(made, default=str))
        os.kill(os.getpid(), signal.SIGKILL)

    asyncio.run(flow())
    return 3  # not reached


def check_recover(work: Path, api, *, agent: str, image: str = SMALL_IMAGE, python: str = sys.executable,
                  timeout: float = 1800.0, clock: Callable[[], float] = time.monotonic) -> dict:
    daytona_rig_harness()
    from rsi_harness.cluster.bluevela.sandbox import recover_cluster_sandboxes

    report = report_base("recover", "recover_ledger_function")
    run_root = work / "runs"
    run_root.mkdir(parents=True, exist_ok=True)
    run_id = "d153-e2b-lc-recover-" + secrets.token_hex(3)
    child = subprocess.run([python, "-B", str(Path(__file__).resolve()), CHILD, "--run-root", str(run_root),
                            "--run-id", run_id, "--image", image, "--agent", agent],
                           capture_output=True, text=True, timeout=timeout, env=dict(os.environ))
    report.update(run_id=run_id, image=image, child_returncode=child.returncode,
                  child_stderr_tail=child.stderr[-600:])
    before = listed(api, {"rsi_run_id": run_id})
    report["listed_before"] = [{"id": b["id"], "role": b["metadata"].get("rsi_role"),
                                "phase": b["metadata"].get("rsi_phase")} for b in before]
    began = clock()
    try:
        report["recovered"] = list(recover_cluster_sandboxes(run_root, run_id))
    except Exception as error:  # noqa: BLE001
        report["recover_error"] = f"{type(error).__name__}: {str(error)[:400]}"
    report["recover_sec"] = round(clock() - began, 2)
    read = api_read(api)
    report["reads_after"] = {b["id"]: wait_gone(read, b["id"], clock=clock)[0][-1] for b in before}
    report["listed_right_after"] = [b["id"] for b in listed(api, {"rsi_run_id": run_id})]
    report["listed_after"], report["listing_empty_after_sec"] = drained(api, {"rsi_run_id": run_id}, clock=clock)
    report["ok"] = (child.returncode == -signal.SIGKILL and report.get("recovered") == [run_id]
                    and len(before) == 2 and not report["listed_after"]
                    and all(v is None for v in report["reads_after"].values()))
    report["summary"] = (f"run {run_id}: the rig child (Judge phase) made 2 envs (network none and public) and was "
                         f"SIGKILLed (rc {child.returncode}); {len(before)} sandboxes listed by rsi_run_id; "
                         f"recover_cluster_sandboxes returned {report.get('recovered')} in {report['recover_sec']} s; "
                         f"reads by id after {report['reads_after']}; listed right after "
                         f"{report['listed_right_after']}, listing empty after {report['listing_empty_after_sec']} s")
    return report


# -- egress ---------------------------------------------------------------------------------------------------------


def probe_env(work: Path, api, *, agent: str, image: str, phase: str, network: str,
              clock: Callable[[], float] = time.monotonic) -> dict:
    """One env of ``image`` with ``network`` through a rig in ``phase``; runs ``e2b_egress``'s Python and shell
    probes in it, destroys it and closes the rig. The result carries the attempts, the raw output and the
    cleanup proof."""
    result: dict[str, Any] = {"phase": phase, "network": network, "image": image}
    rig, _ = rig_for(work, agent, f"egress-{network}", "egress", phase=phase, live=1, lifetime_sec=1800,
                     deadline_sec=3600)
    result["run_id"] = rig.run_id
    try:
        env = rig.start()
        _, broker = dlc.broker_for(env)

        async def flow():
            try:
                began = clock()
                pulled = await broker.pull(image, quota_max_sec=1800)
                result["pull_sec"] = round(clock() - began, 2)
                env_id, status = await dlc.make_env(broker, pulled.handle, network)
                result.update(env_id=env_id, sandbox_id=env_sandbox(api, rig.run_id, env_id),
                              ready=status.get("state") == "ready")
                output = ""
                for argv in (["python3", "-c", e2b_egress.probe_script()], ["sh", "-c", e2b_egress.shell_script()]):
                    outcome = await broker.run(env_id, argv, timeout_sec=300)
                    output += outcome.stdout.decode(errors="replace")
                    result.setdefault("exit_codes", []).append(outcome.exit_code)
                result["output"] = output[-8000:]
                result["attempts"] = e2b_egress.parse(output)
                await broker.call("env_destroy", env_id)
            finally:
                broker.close()

        asyncio.run(flow())
    except Exception as error:  # noqa: BLE001
        result["error"] = f"{type(error).__name__}: {str(error)[:300]}"
    finally:
        proof = rig.close()
    result["cleanup_proof"] = {k: proof.get(k) for k in ("clean", "errors", "recovered", "recover_error")}
    result["run_left"] = drained(api, {"rsi_run_id": rig.run_id}, clock=clock)[0]
    return result


def check_egress(work: Path, api, *, agent: str, image: str | None = None,
                 clock: Callable[[], float] = time.monotonic) -> dict:
    """Work's network none judged by data, with a network public positive control (``e2b_egress``)."""
    image = image or daytona_egress.default_image()
    report = report_base("egress", "egress_block_all")
    blocked = probe_env(work, api, agent=agent, image=image, phase="work", network="none", clock=clock)
    control = probe_env(work, api, agent=agent, image=image, phase="judge", network="public", clock=clock)
    judged = e2b_egress.verdict(blocked.get("attempts") or [], control.get("attempts") or [])
    report.update(image=image, blocked_run=blocked, control_run=control, judged=judged)
    clean = all(r.get("ready") and "error" not in r and r["cleanup_proof"].get("clean") and not r["run_left"]
                for r in (blocked, control))
    report["ok"] = bool(clean and judged["ok"])
    b, c = judged["blocked"], judged["control"]
    report["summary"] = (
        f"egress judged by data (an attempt is open only when the far end sends bytes back: TLS record, HTTP status "
        f"line, DNS answer over UDP and TCP; curl/wget by HTTP status) with {image}. Work env, network none (run "
        f"{blocked['run_id']}, sandbox {blocked.get('sandbox_id')}): {b['attempts']} attempts, open {b['open']}; "
        f"connect accepted then no data: {b['connect_accepted_no_data']}. Positive control, Judge env, network public "
        f"(run {control['run_id']}, sandbox {control.get('sandbox_id')}): {c['attempts']} attempts, open kinds "
        f"{c['open_kinds']} ({len(c['open'])} open). blocked_ok {judged['blocked_ok']}, control_ok "
        f"{judged['control_ok']}; both envs destroyed and rigs clean {clean}")
    return report


# -- main ------------------------------------------------------------------------------------------------------------


# -- capacity (a full team, without filling it) ----------------------------------------------------------------------

# E2B's answer to a create past the team's concurrent sandbox limit (its API,
# packages/api/internal/orchestrator/create_instance.go).
TEAM_FULL = (429, ("you have reached the maximum number of concurrent E2B sandboxes (100). "
                   "If you need more, please visit 'https://e2b.dev/docs/billing'"))


def team_full_refusal() -> Exception:
    """TEAM_FULL as the pinned SDK raises it (``handle_api_exception``)."""
    from types import SimpleNamespace

    from e2b.api import handle_api_exception

    status, message = TEAM_FULL
    return handle_api_exception(SimpleNamespace(status_code=status,
                                                content=json.dumps({"code": status, "message": message})))


class FullTeam:
    """A client factory: the harness's E2B client whose SDK's create raises ``team_full_refusal`` while ``full``
    is set; every other SDK call (listings, reads, kills, templates) goes to E2B."""

    def __init__(self) -> None:
        self.full, self.refused = threading.Event(), 0

    def __call__(self, credentials, settings):
        from rsi_harness.runtime.sandbox_remote import remote_backend

        client = remote_backend("e2b").client(credentials, settings)
        client._e2b = self.sdk(client._e2b)
        return client

    def sdk(self, real):
        team = self

        class Sandbox:
            def __getattr__(self, name):
                return getattr(real.Sandbox, name)

            def create(self, *args, **kwargs):
                if team.full.is_set():
                    team.refused += 1
                    raise team_full_refusal()
                return real.Sandbox.create(*args, **kwargs)

        class Sdk:
            def __getattr__(self, name):
                return getattr(real, name)

        sdk = Sdk()
        sdk.Sandbox = Sandbox()
        return sdk


def check_capacity(work: Path, api, *, agent: str, image: str = SMALL_IMAGE, release_after: float = 30.0,
                   wait_max: float = 300.0, clock: Callable[[], float] = time.monotonic) -> list[dict]:
    team = FullTeam()
    rig, _ = rig_for(work, agent, "capacity", "capacity", inner=team, live=2, lifetime_sec=900, deadline_sec=1800)
    refused = report_base("capacity", "capacity_provider_capacity")
    waited = report_base("capacity", "capacity_wait_d153nel")
    made: list[str] = []
    try:
        env = rig.start()
        _, broker = dlc.broker_for(env)

        async def flow():
            try:
                pulled = await broker.pull(image, quota_max_sec=900)
                team.full.set()
                try:
                    created = await broker.call("env_create", dlc.env_spec(pulled.handle, "none"))
                    made.append(created["env_id"])
                    refused["broker"] = {"refused": False}
                except Exception as error:  # noqa: BLE001 (the refusal is the measurement)
                    refused["broker"] = {"refused": True, "code": getattr(error, "code", None),
                                         "field": getattr(error, "field", None), "text": str(error)[:400]}
                refused["sdk_refusals"] = team.refused
                refused["listed_while_full"] = listed(api, {"rsi_run_id": rig.run_id})
                timer = threading.Timer(release_after, team.full.clear)
                timer.start()
                began = clock()
                try:
                    created = await broker.call("env_create", dlc.env_spec(pulled.handle, "none"), wait_quota=True,
                                                quota_max_sec=wait_max)
                    made.append(created["env_id"])
                    waited["broker"] = {"created": True, "env_id": created["env_id"],
                                        "seconds": round(clock() - began, 2)}
                    waited["sandbox_id"] = env_sandbox(api, rig.run_id, created["env_id"])
                except Exception as error:  # noqa: BLE001
                    waited["broker"] = {"created": False, "seconds": round(clock() - began, 2),
                                        "code": getattr(error, "code", None), "text": str(error)[:400]}
                finally:
                    timer.cancel()
                    team.full.clear()
                waited["sdk_refusals_while_waiting"] = team.refused - refused["sdk_refusals"]
                for env_id in made:
                    await broker.call("env_destroy", env_id)
            finally:
                broker.close()

        asyncio.run(flow())
    except Exception as error:  # noqa: BLE001 (reported; the rig still closes)
        refused.setdefault("error", f"{type(error).__name__}: {str(error)[:300]}")
    finally:
        team.full.clear()
        proof = rig.close()
    run_left = drained(api, {"rsi_run_id": rig.run_id}, clock=clock)[0]
    clean = bool(proof.get("clean")) and not run_left
    for report in (refused, waited):
        report.update(run_id=rig.run_id, image=image, team_full=TEAM_FULL[1], released_after_sec=release_after,
                      wait_max_sec=wait_max, envs=list(made), run_left=run_left, clean=clean,
                      cleanup_proof={k: proof.get(k) for k in ("clean", "errors", "recovered", "recover_error")},
                      form="offline full team (the SDK's create answers E2B's 429); accepted 2026-11-08, issue 17")
    answer = refused.get("broker") or {}
    refused["ok"] = bool(answer.get("refused") and answer.get("code") == "quota"
                         and answer.get("field") == "provider_capacity" and refused.get("sdk_refusals")
                         and refused.get("listed_while_full") == [] and "error" not in refused and clean)
    refused["summary"] = (f"run {rig.run_id}: with the team full (E2B's 429 from the SDK's create) env_create "
                          f"answered {answer.get('code')} {answer.get('field')}; {refused.get('sdk_refusals')} SDK "
                          f"refusals, run sandboxes listed {refused.get('listed_while_full')}; clean {clean}")
    result = waited.get("broker") or {}
    seconds = result.get("seconds") or 0.0
    waited["ok"] = bool(result.get("created") and waited.get("sandbox_id") and release_after <= seconds <= wait_max
                        and waited.get("sdk_refusals_while_waiting") and "error" not in refused and clean)
    waited["summary"] = (f"run {rig.run_id}: env_create with wait_quota made env {result.get('env_id')} (sandbox "
                         f"{waited.get('sandbox_id')}) after {seconds} s, the team let creates through after "
                         f"{release_after} s; {waited.get('sdk_refusals_while_waiting')} refusals waited on; clean "
                         f"{clean}")
    return [refused, waited]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("check", choices=("keymode", "kill", "template", "recover", "egress", "capacity", CHILD))
    parser.add_argument("--work", type=Path)
    parser.add_argument("--agent", required=True, help="the d153_agent tag of every sandbox the check makes")
    parser.add_argument("--report", type=Path, help="the report (kill also writes <stem>-cpu.json, capacity "
                                                     "<stem>-wait.json)")
    parser.add_argument("--release-after", type=float, default=30.0, help="capacity: seconds the team stays full")
    parser.add_argument("--image")
    parser.add_argument("--key-env", default=e2b_rig.KEY_ENV)
    parser.add_argument("--run-root", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--run-id", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.check == CHILD:
        return recover_child(args)
    try:
        if args.work is None:
            raise CheckError("--work DIR is required")
        args.work.mkdir(parents=True, exist_ok=True)
        key = e2b_team.read_key(args.key_env)
        api = e2b_team.Api(key)
        if args.check == "keymode":
            import e2b

            reports = {args.report: check_keymode(e2b, api, key, agent=args.agent)}
        elif args.check == "kill":
            delete, cpu = check_kill(args.work, api, agent=args.agent, image=args.image or SMALL_IMAGE)
            stem = args.report.with_suffix("") if args.report else None
            reports = {args.report: delete, None if stem is None else stem.with_name(stem.name + "-cpu.json"): cpu}
        elif args.check == "template":
            reports = {args.report: check_template(args.work, api, agent=args.agent, image=args.image or SMALL_IMAGE,
                                                   key_env=args.key_env)}
        elif args.check == "recover":
            reports = {args.report: check_recover(args.work, api, agent=args.agent, image=args.image or SMALL_IMAGE)}
        elif args.check == "capacity":
            refused, waited = check_capacity(args.work, api, agent=args.agent, image=args.image or SMALL_IMAGE,
                                             release_after=args.release_after)
            stem = args.report.with_suffix("") if args.report else None
            reports = {args.report: refused, None if stem is None else stem.with_name(stem.name + "-wait.json"): waited}
        else:
            reports = {args.report: check_egress(args.work, api, agent=args.agent, image=args.image)}
    except (CheckError, e2b_team.TeamError, e2b_rig.RigError, OSError, ValueError) as error:
        print(f"e2b_live_checks: {error}", file=sys.stderr)
        return 2
    ok = True
    for path, report in reports.items():
        dlc.write_report(report, path)
        ok = ok and report["ok"]
        print(json.dumps({k: report.get(k) for k in ("check_id", "ok", "summary")}, sort_keys=True), flush=True)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
