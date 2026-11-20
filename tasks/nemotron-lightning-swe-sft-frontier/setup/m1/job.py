#!/usr/bin/env python3
"""The body of an M1 rig Slurm job (standard library only).

For each broker group it starts ``broker.py`` (harness venv) on the node,
waits for its endpoint, runs the group's steps with the endpoint
environment, stops the broker and keeps its cleanup proof. Steps:

* ``smoke``: ``smoke.py`` (public client API, stdlib);
* ``verify``: offline gold and empty verify of the SWE-V instance through
  NeMo Evaluator's own ``HarborEnvironment.verify`` (``nel_run.py verify``);
* ``record-tb``: Terminus 2 recording and capture bytes (``nel_run.py``);
* ``record-oh``: OpenHands recording (``nel_run.py``);
* ``scenario-a``, ``scenario-b``, ``scenario-c``: ``scenarios.py`` (each
  trial a production shard process, ``trial.py``);
* ``b3``: ``smoke.py --b3`` against its own broker with tiny request slots;
* ``sif``: the Apptainer isolation probe, a SIF of the SWE-V image by digest
  and a command in it without network (``apptainer_sif.py``).

Outputs stay below ``<work>/runs``; ``job-<id>.json`` summarizes them.
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from common import TASK_ROOT, load_site, log, require, stamp, write_json  # noqa: E402

NEL_STEPS = {"verify", "record-tb", "record-oh"}
SCENARIOS = {"scenario-a", "scenario-b", "scenario-c"}


def sweep_stale_endpoints(node_tmp: Path) -> list[str]:
    """Remove endpoint directories an earlier rig broker on this node left
    behind (``d153m1-*``, owned by this user, whose broker is not alive)."""
    import shutil

    removed = []
    for path in node_tmp.glob("d153m1-*"):
        try:
            if not path.is_dir() or path.is_symlink() or path.stat().st_uid != os.getuid():
                continue
            pid_file = path / "broker.pid"
            if pid_file.exists() and Path(f"/proc/{pid_file.read_text().strip()}").exists():
                continue
            shutil.rmtree(path)
            removed.append(str(path))
        except OSError:
            pass
    return removed


def endpoint_env(run_dir: Path) -> dict[str, str]:
    env = {}
    for line in (run_dir / "endpoint.env").read_text().splitlines():
        if line.startswith("export "):
            key, _, value = line[len("export "):].partition("=")
            env[key] = value
    return env


def run_group(work: Path, name: str, broker_args: list[str], steps: list[str], summary: dict) -> None:
    runs = work / "runs"
    run_id = f"m1-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}-{name}-{secrets.token_hex(2)}"
    run_dir = runs / run_id
    logs = work / "logs" / run_id
    logs.mkdir(parents=True, exist_ok=True)
    harness_py = work / "venv" / "harness" / "bin" / "python"
    broker_log = open(logs / "broker.log", "w")
    log(f"group {name}: broker run {run_id}")
    broker = subprocess.Popen(
        [str(harness_py), str(HERE / "broker.py"), "--runs-root", str(runs), "--run-id", run_id, *broker_args],
        stdout=broker_log, stderr=subprocess.STDOUT, cwd=str(HERE),
        env=dict(os.environ, CUDA_VISIBLE_DEVICES=""),
    )
    group = {"run_id": run_id, "broker_args": broker_args, "steps": {}, "started": stamp()}
    summary["groups"].append(group)
    try:
        deadline = time.monotonic() + 300
        while not (run_dir / "ready").exists():
            if broker.poll() is not None:
                raise RuntimeError(f"broker exited with {broker.returncode} before ready")
            if time.monotonic() > deadline:
                raise RuntimeError("broker not ready within 300 s")
            time.sleep(1)
        # The endpoint's py directory is bound read only in production;
        # clients here must not write __pycache__ into it.
        env = dict(os.environ, CUDA_VISIBLE_DEVICES="", PYTHONDONTWRITEBYTECODE="1", **endpoint_env(run_dir))
        env["D153_M1_RUN_DIR"] = str(run_dir)
        library = TASK_ROOT / "environment" / "tools"
        if (library / "d153nel" / "__init__.py").is_file():
            # The d153nel plug points of nel_run.py import it by name;
            # trial.py loads it by file location as entry.py does.
            env["PYTHONPATH"] = str(library)
        for step in steps:
            out = run_dir / "steps" / step
            out.mkdir(parents=True, exist_ok=True)
            if step == "sif":
                argv = [sys.executable, str(HERE / "job.py"), "--sif-step", str(out)]
            elif step in ("smoke", "b3"):
                argv = [sys.executable, str(HERE / "smoke.py"), "--out", str(out)] + (["--b3"] if step == "b3" else [])
            elif step in NEL_STEPS:
                argv = [str(work / "venv" / "nel" / "bin" / "python"), str(HERE / "nel_run.py"), step, "--out", str(out)]
            elif step in SCENARIOS:
                argv = [str(work / "venv" / "nel" / "bin" / "python"), str(HERE / "scenarios.py"), step[-1].upper(), "--out", str(out)]
            else:
                raise SystemExit(f"unknown step {step}")
            started = time.monotonic()
            log(f"step {step}: {' '.join(argv)}")
            with open(logs / f"{step}.log", "w") as stream:
                code = subprocess.run(argv, stdout=stream, stderr=subprocess.STDOUT, cwd=str(HERE), env=env).returncode
            group["steps"][step] = {"exit": code, "seconds": round(time.monotonic() - started, 1),
                                    "log": str(logs / f"{step}.log"), "out": str(out)}
            log(f"step {step}: exit {code}")
            write_json(work / "logs" / f"job-{summary['job']}.json", summary)
    except Exception as error:  # noqa: BLE001
        group["error"] = f"{type(error).__name__}: {error}"
        log(f"group {name}: {group['error']}")
    finally:
        if run_dir.exists():
            (run_dir / "stop").write_text(stamp() + "\n")
        try:
            broker.wait(timeout=600)
        except subprocess.TimeoutExpired:
            broker.terminate()
            broker.wait(timeout=60)
        broker_log.close()
        group["broker_exit"] = broker.returncode
        cleanup = run_dir / "cleanup.json"
        group["cleanup"] = json.loads(cleanup.read_text()) if cleanup.exists() else None
        group["finished"] = stamp()
        write_json(work / "logs" / f"job-{summary['job']}.json", summary)


def sif_step(out: Path) -> int:
    """Apptainer on the compute node: the isolation probe, a SIF of the rig's
    SWE-V image by digest, and a command in it without network."""
    from common import PINS

    report = {"at": stamp()}
    helper = [sys.executable, str(HERE / "apptainer_sif.py")]
    probe = subprocess.run(helper + ["probe"], capture_output=True, text=True)
    report["probe"] = {"rc": probe.returncode, "stdout": probe.stdout.strip()[-800:]}
    build = subprocess.run(helper + ["build", "--ref", PINS["images"]["swe"]["ref"]], capture_output=True, text=True)
    report["build"] = {"rc": build.returncode, "stdout": build.stdout.strip()[-1500:], "stderr": build.stderr.strip()[-800:]}
    if build.returncode == 0:
        sif = json.loads(build.stdout)["sif"]
        run = subprocess.run(helper + ["run", "--sif", sif, "--pwd", "/", "--", "/bin/sh", "-c",
                                       "ls /testbed | head -3; /opt/miniconda3/bin/python3.11 -c "
                                       "\"import socket; s=socket.socket(); s.settimeout(3)\n"
                                       "try:\n s.connect(('1.1.1.1', 80)); print('net: open')\n"
                                       "except OSError as e:\n print('net: blocked', e.errno)\""],
                             capture_output=True, text=True)
        report["run"] = {"rc": run.returncode, "stdout": run.stdout.strip(), "stderr": run.stderr.strip()[-400:]}
    write_json(out / "sif.json", report)
    ok = probe.returncode == 0 and build.returncode == 0 and "net: blocked" in report.get("run", {}).get("stdout", "")
    return 0 if ok else 1


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--steps", default="smoke,verify")
    parser.add_argument("--b3", action="store_true", help="also run the B3 group")
    parser.add_argument("--sif-step", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.sif_step:
        return sif_step(Path(args.sif_step))
    site = load_site()
    work = Path(require(site, "D153_M1_WORKDIR"))
    job = os.environ.get("SLURM_JOB_ID", f"local-{secrets.token_hex(3)}")
    stale = sweep_stale_endpoints(Path(site.get("D153_M1_NODE_TMP") or "/tmp"))
    summary = {"job": job, "node": os.uname().nodename, "started": stamp(), "groups": [], "stale_endpoints_removed": stale,
               "gpu_env": {k: os.environ.get(k) for k in ("CUDA_VISIBLE_DEVICES", "SLURM_JOB_GPUS", "SLURM_STEP_GPUS")}}
    steps = [s for s in args.steps.split(",") if s]
    if steps:
        run_group(work, "main", ["--phase", "judge"], steps, summary)
    if args.b3:
        run_group(work, "b3", ["--phase", "judge", "--slots", "1,1,8"], ["b3"], summary)
    summary["finished"] = stamp()
    write_json(work / "logs" / f"job-{job}.json", summary)
    bad = [g for g in summary["groups"] if g.get("error") or g.get("broker_exit") != 0
           or any(s["exit"] for s in g["steps"].values())]
    log(f"job done: {len(bad)} group(s) with failures")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
