"""Offline tests of the held allocation shim (setup/operator/held).

Run from the task root: ``python -m pytest setup/tests/test_held_shim.py``.
No cluster: a fake Slurm (written to a temporary directory) stands in for
the real commands. It keeps one held job and runs each step's script as a
local process, records every call, and answers scontrol, squeue, sacct and
scancel the way the shim reads them. The harness's own ``SlurmScheduler``
(bundled RSI-Harness, skipped when it is not importable) drives the shim:
success, a failing exit code, cancellation with and without a script that
ignores SIGTERM, two concurrent jobs, a pending and an ended hold, refusals,
the guards that keep the held job alive, and the plain Slurm fallback.
"""

from __future__ import annotations

import json
import os
import signal
import stat
import subprocess
import sys
import time
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
HELD = ROOT / "setup" / "operator" / "held"
SHIM = HELD / "heldslurm.py"
TOOLS = ("sbatch", "squeue", "sacct", "scancel", "scontrol", "srun")
HARNESS_SRC = ROOT.parent / "RSI-Harness" / "src"
PROFILE = ROOT / "setup" / "operator" / "slurm-profile.example.toml"
HOLD = "4242"

sys.path.insert(0, str(HELD))
import heldslurm  # noqa: E402

FAKE_SLURM = r'''
import fcntl, json, os, signal, subprocess, sys, time
from pathlib import Path

STATE = Path(os.environ["FAKE_SLURM_STATE"])


def log(tool, argv):
    line = json.dumps({"tool": tool, "argv": argv, "t": time.time()}) + "\n"
    fd = os.open(STATE / "calls.jsonl", os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    os.write(fd, line.encode())
    os.close(fd)


def load(path):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None


def save(path, value):
    path = Path(path)
    tmp = path.with_name(f".{path.name}.{os.getpid()}")
    tmp.write_text(json.dumps(value))
    os.replace(tmp, path)


def hold():
    return load(STATE / "hold.json")


def steps():
    out = {}
    for path in (STATE / "steps").glob("*.json"):
        value = load(path)
        if value:
            out[path.stem] = value
    return out


def value_of(argv, name):
    for index, token in enumerate(argv):
        if token.startswith(name + "="):
            return token.split("=", 1)[1]
        if token == name and index + 1 < len(argv):
            return argv[index + 1]
    return None


def scontrol(argv):
    if argv[:2] == ["show", "hostnames"]:
        text = argv[2]
        if "[" in text:
            prefix, rest = text.split("[", 1)
            low, high = rest.rstrip("]").split("-")
            print("\n".join(f"{prefix}{n:0{len(low)}d}" for n in range(int(low), int(high) + 1)))
        else:
            print("\n".join(text.split(",")))
        return 0
    if argv[:2] == ["show", "job"]:
        job = argv[-1]
        failing = STATE / "scontrol_fail"
        if failing.exists() and int(failing.read_text()) > 0:
            failing.write_text(str(int(failing.read_text()) - 1))
            print("slurm_load_jobs error: Socket timed out on send/recv operation", file=sys.stderr)
            return 1
        h = hold()
        if h is None or job != h["id"]:
            print("slurm_load_jobs error: Invalid job id specified", file=sys.stderr)
            return 1
        tres = f"cpu={h['cpus']},mem={h['mem']},node=1,billing=1,gres/gpu={h['gpus']}"
        running = h["state"] == "RUNNING"
        print(f"JobId={h['id']} JobName=hold JobState={h['state']} RunTime={h['run'] if running else '00:00:00'} "
              f"TimeLimit={h['limit']} Partition={h['partition']} NodeList={h['node'] if running else ''} "
              f"NumNodes=1 NumCPUs={h['cpus']} ReqTRES={tres} AllocTRES={tres if running else '(null)'}")
        return 0
    return 0


def squeue(argv):
    if "--format=%j" in argv:
        print("hold-job\nsomeone-else")
    return 0


def sacct(argv):
    jobs = value_of(argv, "--jobs") or ""
    lag = float(os.environ.get("FAKE_SACCT_LAG", "0") or 0)
    # the held job ended under a running step: Slurm first records the step
    # with the job's end (COMPLETED 0:0), then the step's own end
    flip = float(os.environ.get("FAKE_SACCT_FLIP", "0") or 0)
    with_end = "End" in (value_of(argv, "--format") or "").split(",")
    for job in jobs.split(","):
        if "." in job:
            step = load(STATE / "steps" / (job.split(".", 1)[1] + ".json"))
            if not step:
                continue
            ended = step.get("ended")
            end = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(ended)) if ended else "Unknown"
            tail = f"|{end}" if with_end else ""
            if ended and time.time() - ended < lag:
                print(f"{job}|RUNNING|0:0|Unknown" if with_end else f"{job}|RUNNING|0:0")  # slurmdbd lags
            elif ended and time.time() - ended < flip:
                print(f"{job}|COMPLETED|0:0{tail}")
            else:
                print(f"{job}|{step['state']}|{step['exit']}{tail}")
    return 0


def scancel(argv):
    sig = value_of(argv, "--signal")
    ids = [token for token in argv if not token.startswith("-")]
    rc = 0
    for job in ids:
        h = hold()
        if job == h["id"]:
            h["state"] = "CANCELLED"
            save(STATE / "hold.json", h)
            continue
        if "." not in job:
            continue
        path = STATE / "steps" / (job.split(".", 1)[1] + ".json")
        step = load(path)
        if not step or step["state"] != "RUNNING":
            print(f"scancel: error: Kill job error on job step id {job}: Invalid job id specified", file=sys.stderr)
            rc = 1
            continue
        number = getattr(signal, "SIG" + sig) if sig else signal.SIGKILL
        if not sig:
            step["cancelled_by"] = os.getuid()
            save(path, step)
        try:
            os.killpg(step["pid"], number)
        except (ProcessLookupError, PermissionError):  # ended; a zombie group gives EPERM on some systems
            pass
    return rc


ABORT = []


def srun(argv):
    job = value_of(argv, "--jobid")
    h = hold()
    if job != h["id"]:
        print(f"srun: error: Unable to confirm allocation for job {job}: Invalid job id specified", file=sys.stderr)
        return 1
    if h["state"] != "RUNNING":
        print(f"srun: error: Unable to confirm allocation for job {job}: Job is pending execution", file=sys.stderr)
        return 1
    gres = value_of(argv, "--gres") or ""
    gpus = int(gres.split(":")[-1]) if gres.startswith("gpu") else 0
    overlap = "--overlap" in argv
    command = []
    for index, token in enumerate(argv):
        if not token.startswith("-"):
            command = argv[index:]
            break
    signal.signal(signal.SIGTERM, lambda *_: ABORT.append(1))
    print(f"srun: jobid {job}: nodes(1):`{h['node']}'", file=sys.stderr, flush=True)
    while True:
        # the step's resources are checked and taken under one lock, as slurmctld does
        with open(STATE / "steps.lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            busy = sum(s["gpus"] for s in steps().values() if s["state"] == "RUNNING" and not s["overlap"])
            if not gpus or overlap or busy + gpus <= h["gpus"]:
                number = len(list((STATE / "steps").glob("*.json")))
                path = STATE / "steps" / f"{number}.json"
                save(path, {"state": "RUNNING", "exit": "0:0", "gpus": gpus, "overlap": overlap, "pid": 0,
                            "name": value_of(argv, "--job-name")})
                break
        if ABORT:
            print("srun: Cancelled pending job step with signal 15", file=sys.stderr)
            print(f"srun: error: Unable to create step for job {job}: Job/step already completing or completed",
                  file=sys.stderr)
            return 1
        time.sleep(0.02)
    env = dict(os.environ, SLURM_JOB_ID=job, SLURM_STEP_ID=str(number))
    if gpus:
        env["CUDA_VISIBLE_DEVICES"] = ",".join(str(i) for i in range(gpus))
    out = (value_of(argv, "--output") or "/dev/null").replace("%%", "%")
    err = (value_of(argv, "--error") or out).replace("%%", "%")
    with open(out, "w") as stdout, open(err, "a" if err == out else "w") as stderr:
        child = subprocess.Popen(command, stdout=stdout, stderr=stderr, cwd=value_of(argv, "--chdir"), env=env,
                                 start_new_session=True, stdin=subprocess.DEVNULL)
    step = load(path)
    step["pid"] = child.pid
    save(path, step)
    print(f"srun: launching StepId={job}.{number} on host {h['node']}, 1 tasks: 0", file=sys.stderr, flush=True)
    signal.signal(signal.SIGTERM, lambda *_: os.killpg(child.pid, signal.SIGTERM))
    rc = child.wait()
    step = load(path)
    forced = STATE / "force_state"
    if forced.exists():  # the test names the end Slurm records (OOM, TIMEOUT, the held job's end)
        state, code = forced.read_text().strip().split("|")
        forced.unlink()
    elif step.get("cancelled_by") is not None:
        state, code = f"CANCELLED by {step['cancelled_by']}", f"0:{-rc}" if rc < 0 else f"{rc}:0"
    else:
        state, code = "COMPLETED" if rc == 0 else "FAILED", f"0:{-rc}" if rc < 0 else f"{rc}:0"
    step.update(state=state, exit=code, ended=time.time())
    save(path, step)
    return 128 - rc if rc < 0 else rc


def sbatch(argv):
    print("777")
    return 0


def main(tool, argv):
    log(tool, argv)
    sys.exit({"scontrol": scontrol, "squeue": squeue, "sacct": sacct, "scancel": scancel, "srun": srun,
              "sbatch": sbatch}[tool](argv))
'''


@pytest.fixture
def cluster(tmp_path, monkeypatch):
    fake = tmp_path / "fake"
    (fake / "bin").mkdir(parents=True)
    (fake / "state" / "steps").mkdir(parents=True)
    (fake / "fakeslurm.py").write_text(FAKE_SLURM)
    for tool in TOOLS:
        path = fake / "bin" / tool
        path.write_text(f"#!{sys.executable}\nimport sys\nsys.path.insert(0, {str(fake)!r})\n"
                        f"import fakeslurm\nfakeslurm.main({tool!r}, sys.argv[1:])\n")
        path.chmod(0o755)
    state = fake / "state"
    hold = {"id": HOLD, "state": "RUNNING", "node": "node001", "cpus": 8, "mem": "64G", "gpus": 2,
            "limit": "02:00:00", "run": "00:01:00", "partition": "gpu"}
    (state / "hold.json").write_text(json.dumps(hold))
    env = {"FAKE_SLURM_STATE": str(state), "HOLD_SLURM_BIN": str(fake / "bin"), "HOLD_JOB": HOLD,
           "HOLD_STATE_DIR": str(tmp_path / "records"), "HOLD_PYTHON": sys.executable,
           "HOLD_POLL_SECONDS": "0.05", "HOLD_KILL_WAIT": "1", "HOLD_ACCOUNTING_WAIT": "5",
           "HOLD_STALE_SECONDS": "30"}
    for name in ("HOLD_RELEASE", "HOLD_ALLOW_SHORT", "HOLD_OVERLAP", "HOLD_QUEUE", "HOLD_END_MARGIN",
                 "FAKE_SACCT_LAG", "FAKE_SACCT_FLIP"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    box = Cluster(tmp_path, state)
    yield box
    box.cleanup()


class Cluster:
    def __init__(self, root: Path, state: Path) -> None:
        self.root, self.state = root, state

    def set_hold(self, **changes) -> None:
        path = self.state / "hold.json"
        value = json.loads(path.read_text())
        value.update(changes)
        path.write_text(json.dumps(value))

    def hold(self) -> dict:
        return json.loads((self.state / "hold.json").read_text())

    def calls(self, tool: str | None = None) -> list[list[str]]:
        path = self.state / "calls.jsonl"
        if not path.exists():
            return []
        rows = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
        return [row["argv"] for row in rows if tool is None or row["tool"] == tool]

    def record(self, job_id: str) -> Path:
        return Path(os.environ["HOLD_STATE_DIR"]) / job_id

    def script(self, name: str, body: str) -> Path:
        path = self.root / f"{name}.sh"
        path.write_text("#!/bin/bash\n" + body + "\n")
        path.chmod(0o700)
        return path

    def cleanup(self) -> None:
        records = Path(os.environ.get("HOLD_STATE_DIR", self.root / "records"))
        for record in records.glob("*"):
            for name in ("supervisor.json", "srun.json"):
                value = heldslurm.read_json(record / name) or {}
                if value.get("pid") and not (record / "final.json").exists():
                    try:
                        os.kill(value["pid"], signal.SIGKILL)
                    except (ProcessLookupError, PermissionError):
                        pass
        for path in (self.state / "steps").glob("*.json"):
            pid = (heldslurm.read_json(path) or {}).get("pid")
            if pid:
                try:
                    os.killpg(pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass


def tool(name: str, *args: str, env: dict | None = None, input_text: str | None = None):
    return subprocess.run([str(HELD / "bin" / name), *args], capture_output=True, text=True, env=env,
                          input=input_text, timeout=60)


def _harness():
    if str(HARNESS_SRC) not in sys.path:
        sys.path.insert(0, str(HARNESS_SRC))
    try:
        from rsi_harness.cluster.schedulers import slurm
        from rsi_harness import errors
    except Exception as error:  # noqa: BLE001
        pytest.skip(f"the bundled harness is not importable here: {error}")
    return slurm, errors


def scheduler():
    slurm, _ = _harness()
    return slurm.SlurmScheduler(**{f"{kind}_binary": str(HELD / "bin" / name) for kind, name in (
        ("submit", "sbatch"), ("status", "squeue"), ("cancel", "scancel"), ("accounting", "sacct"))})


def spec(cluster: Cluster, script: Path, *, name: str = "mt-rsi-task-agent-run-op", gpus: int = 1,
         walltime: str = "00:10", **extra):
    slurm, _ = _harness()
    run = cluster.root / "run"
    run.mkdir(exist_ok=True)
    return slurm.SlurmJobSpec(name=name, queue="gpu", group="acct", cpu_slots=2, memory_mb=1024,
                              walltime=walltime, stdout_path=run / "slurm.%j.out", stderr_path=run / "slurm.%j.err",
                              script_path=script, gpu_count=gpus, local_tmp_mb=100, exclusive=True, **extra)


def wait_state(job_id: str, wanted: str, timeout: float = 20.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        out = tool("squeue", "--noheader", f"--jobs={job_id}", "--format=%i|%T").stdout.strip()
        if out == f"{job_id}|{wanted}":
            return
        time.sleep(0.05)
    raise AssertionError(f"{job_id} never reached {wanted}")


def bare_hold_cancels(cluster: Cluster) -> list[list[str]]:
    return [argv for argv in cluster.calls("scancel") if HOLD in argv or any(a.startswith(HOLD + ".b") for a in argv)]


# == the harness's scheduler against the shim ===============================


def test_success_runs_as_one_step_of_the_hold(cluster):
    script = cluster.script("ok", 'echo "job=$SLURM_JOB_ID shim=$HELD_SHIM_JOB_ID gpus=$CUDA_VISIBLE_DEVICES"\n'
                                  'echo to-err >&2')
    sched = scheduler()
    job_id = sched.submit(spec(cluster, script))
    assert heldslurm.is_shim_id(job_id) and heldslurm.hold_of(job_id) == HOLD
    assert job_id == str(heldslurm.SHIM_BASE + int(HOLD) * heldslurm.SEQ_LIMIT + 1)
    states = []
    result = sched.wait(job_id, poll_seconds=0.05, on_state=states.append)
    assert (result.state, result.exit_code) == ("COMPLETED", 0)
    assert states[-1] == "COMPLETED" and set(states) <= {"PENDING", "RUNNING", "COMPLETING", "COMPLETED"}
    run = cluster.root / "run"
    assert (run / f"slurm.{job_id}.out").read_text() == f"job={HOLD} shim={job_id} gpus=0\n"
    assert (run / f"slurm.{job_id}.err").read_text() == "to-err\n"
    [argv] = cluster.calls("srun")
    assert argv[:7] == [f"--jobid={HOLD}", "--job-name=mt-rsi-task-agent-run-op", "--nodes=1", "--ntasks=1",
                        "--cpus-per-task=2", "--exact", "--export=ALL"]
    assert {"--mem=1024M", "--gres=gpu:1", "--time=10", "--verbose", "--input=none"} <= set(argv)
    assert not any(a.startswith(("--overlap", "--tmp", "--exclusive", "--partition", "--account")) for a in argv)
    # the step runs a copy of the script, as sbatch does
    assert argv[-1] == str(cluster.record(job_id) / "script")
    final = json.loads((cluster.record(job_id) / "final.json").read_text())
    assert final["step"] == f"{HOLD}.0" and final["node"] == "node001"
    assert cluster.hold()["state"] == "RUNNING" and not bare_hold_cancels(cluster)


def test_failure_keeps_the_exit_code(cluster):
    script = cluster.script("fail", "echo failing; exit 3")
    sched = scheduler()
    job_id = sched.submit(spec(cluster, script))
    result = sched.wait(job_id, poll_seconds=0.05)
    assert (result.state, result.exit_code) == ("FAILED", 3)
    accounting = tool("sacct", "--noheader", "--parsable2", "--allocations", f"--jobs={job_id}",
                      "--format=JobIDRaw,State%32,ExitCode")
    assert accounting.stdout == f"{job_id}|FAILED|3:0\n"
    # squeue no longer lists it, as Slurm purges an ended job
    assert tool("squeue", "--noheader", f"--jobs={job_id}", "--format=%i|%T").stdout == ""


def test_cancel_signals_only_the_step(cluster):
    marker = cluster.root / "term"
    script = cluster.script("long", f"trap 'echo term > {marker}; exit 143' TERM\nsleep 60 & wait $!")
    sched = scheduler()
    job_id = sched.submit(spec(cluster, script))
    wait_state(job_id, "RUNNING")
    sched.cancel(job_id)
    result = sched.wait(job_id, poll_seconds=0.05)
    assert result.state.startswith("CANCELLED") and result.exit_code == 143
    assert marker.read_text() == "term\n"
    scancels = cluster.calls("scancel")
    assert [f"--signal=CONT", f"{HOLD}.0"] in scancels and [f"--signal=TERM", f"{HOLD}.0"] in scancels
    assert cluster.hold()["state"] == "RUNNING" and not bare_hold_cancels(cluster)
    again = tool("scancel", job_id)
    assert again.returncode == 1 and "already completing or completed" in again.stderr


def test_cancel_escalates_to_sigkill_after_the_kill_wait(cluster):
    script = cluster.script("stubborn", "trap '' TERM\nfor i in $(seq 600); do sleep 0.1; done")
    sched = scheduler()
    job_id = sched.submit(spec(cluster, script))
    wait_state(job_id, "RUNNING")
    started = time.time()
    sched.cancel(job_id)
    result = sched.wait(job_id, poll_seconds=0.05)
    # the harness reads the state's first word; the record keeps who cancelled
    assert (result.state, result.exit_code) == ("CANCELLED", 137)
    assert json.loads((cluster.record(job_id) / "final.json").read_text())["state"] == f"CANCELLED by {os.getuid()}"
    assert time.time() - started >= 1.0  # HOLD_KILL_WAIT
    assert [f"{HOLD}.0"] in cluster.calls("scancel") and not bare_hold_cancels(cluster)


def test_a_second_gpu_job_is_refused_while_the_first_is_active(cluster):
    _, errors = _harness()
    sched = scheduler()
    gate = cluster.root / "go"
    first = sched.submit(spec(cluster, cluster.script("a", f"while [ ! -e {gate} ]; do sleep 0.05; done"),
                              name="job-a", gpus=2))
    for wanted in (2, 1):
        with pytest.raises(errors.InfrastructureError, match="already hold 2 of the held job's 2") as caught:
            sched.submit(spec(cluster, cluster.script("b", "true"), name="job-b", gpus=wanted))
        assert first in str(caught.value) and "HOLD_QUEUE=1" in str(caught.value)
    # a CPU only job (an image build, a probe) still goes beside it
    cpu = sched.submit(spec(cluster, cluster.script("c", "true"), name="job-c", gpus=0))
    assert sched.wait(cpu, poll_seconds=0.05).state == "COMPLETED"
    gate.touch()
    assert sched.wait(first, poll_seconds=0.05).state == "COMPLETED"
    # once it ended, the GPUs are free again
    after = sched.submit(spec(cluster, cluster.script("d", "true"), name="job-d", gpus=2))
    assert sched.wait(after, poll_seconds=0.05).state == "COMPLETED"
    assert len(cluster.calls("srun")) == 3


def test_cpus_and_memory_held_by_active_jobs_are_refused_too(cluster, monkeypatch):
    gate = cluster.root / "go"
    hog = cluster.script("hog", f"while [ ! -e {gate} ]; do sleep 0.05; done")
    first = tool("sbatch", "--parsable", "-c", "6", "--mem=40G", "--time=5", "--output=/dev/null", str(hog))
    assert first.returncode == 0, first.stderr
    cpus = tool("sbatch", "--parsable", "-c", "4", "--mem=1G", "--time=5", "--output=/dev/null", "--wrap", "true")
    assert cpus.returncode == 1 and "asks 4 CPUs" in cpus.stderr and "already hold 6 of the held job's 8" in cpus.stderr
    memory = tool("sbatch", "--parsable", "-c", "1", "--mem=30G", "--time=5", "--output=/dev/null", "--wrap", "true")
    assert memory.returncode == 1 and "asks 30720 MiB of memory" in memory.stderr
    small = tool("sbatch", "--parsable", "-c", "2", "--mem=8G", "--time=5", "--output=/dev/null", "--wrap", "true")
    assert small.returncode == 0, small.stderr
    monkeypatch.setenv("HOLD_OVERLAP", "1")  # overlapping steps share CPUs and memory
    shared = tool("sbatch", "--parsable", "-c", "4", "--mem=30G", "--time=5", "--output=/dev/null", "--wrap", "true")
    assert shared.returncode == 0, shared.stderr
    gate.touch()
    sched = scheduler()
    for job_id in (first.stdout.strip(), small.stdout.strip(), shared.stdout.strip()):
        assert sched.wait(job_id, poll_seconds=0.05).state == "COMPLETED"


def test_concurrent_gpu_submissions_accept_exactly_one(cluster):
    gate = cluster.root / "go"
    script = cluster.script("race", f"while [ ! -e {gate} ]; do sleep 0.05; done")
    argv = [str(HELD / "bin" / "sbatch"), "--parsable", "--gres=gpu:2", "--time=5", "--output=/dev/null", str(script)]
    procs = [subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for _ in range(4)]
    outcomes = [(proc.wait(timeout=60), proc.stdout.read().strip(), proc.stderr.read()) for proc in procs]
    accepted = [out for rc, out, _ in outcomes if rc == 0]
    refused = [err for rc, _, err in outcomes if rc == 1]
    assert len(accepted) == 1 and len(refused) == 3, outcomes
    assert all("already hold 2" in err for err in refused)
    gate.touch()
    assert scheduler().wait(accepted[0], poll_seconds=0.05).state == "COMPLETED"


def test_two_gpu_jobs_queue_with_hold_queue_and_cpu_jobs_share(cluster, monkeypatch):
    monkeypatch.setenv("HOLD_QUEUE", "1")
    stamp = 'echo "$(python3 -c "import time; print(time.time())")"'
    body = f"{stamp}\nsleep 0.6\n{stamp}"
    sched = scheduler()
    # two jobs that each want both GPUs: the second waits for the first
    first = sched.submit(spec(cluster, cluster.script("a", body), name="job-a", gpus=2))
    second = sched.submit(spec(cluster, cluster.script("b", body), name="job-b", gpus=2))
    assert first != second
    results = [sched.wait(job, poll_seconds=0.05) for job in (first, second)]
    assert [(r.state, r.exit_code) for r in results] == [("COMPLETED", 0), ("COMPLETED", 0)]
    times = [[float(x) for x in (cluster.root / "run" / f"slurm.{job}.out").read_text().split()]
             for job in (first, second)]
    a, b = sorted(times)
    assert b[0] >= a[1]
    # two CPU only jobs run side by side
    third = sched.submit(spec(cluster, cluster.script("c", body), name="job-c", gpus=0))
    fourth = sched.submit(spec(cluster, cluster.script("d", body), name="job-d", gpus=0))
    for job in (third, fourth):
        assert sched.wait(job, poll_seconds=0.05).state == "COMPLETED"
    c, d = sorted([[float(x) for x in (cluster.root / "run" / f"slurm.{job}.out").read_text().split()]
                   for job in (third, fourth)])
    assert d[0] < c[1]
    assert "--gres=none" in cluster.calls("srun")[-1]
    assert len({json.loads((cluster.record(job) / "final.json").read_text())["step"]
                for job in (first, second, third, fourth)}) == 4


def test_overlap_is_opt_in(cluster, monkeypatch):
    monkeypatch.setenv("HOLD_OVERLAP", "1")
    sched = scheduler()
    job_id = sched.submit(spec(cluster, cluster.script("o", "true")))
    assert sched.wait(job_id, poll_seconds=0.05).state == "COMPLETED"
    assert "--overlap" in cluster.calls("srun")[-1]


def test_a_pending_hold_keeps_the_job_pending(cluster):
    cluster.set_hold(state="PENDING")
    sched = scheduler()
    job_id = sched.submit(spec(cluster, cluster.script("p", "echo ran")))
    wait_state(job_id, "PENDING")
    time.sleep(0.3)
    assert tool("squeue", "--noheader", f"--jobs={job_id}", "--format=%i|%T").stdout == f"{job_id}|PENDING\n"
    assert not cluster.calls("srun")
    cluster.set_hold(state="RUNNING")
    assert sched.wait(job_id, poll_seconds=0.05).state == "COMPLETED"


def test_a_hold_that_ends_first_fails_the_job(cluster):
    cluster.set_hold(state="PENDING")
    sched = scheduler()
    job_id = sched.submit(spec(cluster, cluster.script("e", "true")))
    wait_state(job_id, "PENDING")
    cluster.set_hold(state="COMPLETED")
    result = sched.wait(job_id, poll_seconds=0.05)
    assert (result.state, result.exit_code) == ("FAILED", 1)
    assert "COMPLETED" in json.loads((cluster.record(job_id) / "final.json").read_text())["reason"]


def test_cancel_while_pending(cluster):
    cluster.set_hold(state="PENDING")
    sched = scheduler()
    job_id = sched.submit(spec(cluster, cluster.script("c", "true")))
    wait_state(job_id, "PENDING")
    sched.cancel(job_id)
    result = sched.wait(job_id, poll_seconds=0.05)
    assert result.state.startswith("CANCELLED") and result.exit_code == 1
    assert not cluster.calls("srun") and not cluster.calls("scancel")


def test_cancel_while_waiting_for_step_resources(cluster, monkeypatch):
    monkeypatch.setenv("HOLD_QUEUE", "1")
    sched = scheduler()
    blocker = sched.submit(spec(cluster, cluster.script("blocker", "sleep 1"), name="blocker", gpus=2))
    wait_state(blocker, "RUNNING")
    waiting = sched.submit(spec(cluster, cluster.script("waiting", "true"), name="waiting", gpus=2))
    time.sleep(0.4)
    assert tool("squeue", "--noheader", f"--jobs={waiting}", "--format=%i|%T").stdout == f"{waiting}|PENDING\n"
    sched.cancel(waiting)
    result = sched.wait(waiting, poll_seconds=0.05)
    assert result.state.startswith("CANCELLED") and result.exit_code == 1
    assert sched.wait(blocker, poll_seconds=0.05).state == "COMPLETED"


def test_refusals_create_no_job(cluster, monkeypatch):
    _, errors = _harness()
    sched = scheduler()
    script = cluster.script("r", "true")
    cases = [
        (spec(cluster, script, gpus=4), "asks 4 GPUs, the held job has 2"),
        (spec(cluster, script, walltime="03:00"), "HOLD_ALLOW_SHORT=1"),
        (spec(cluster, script, excluded_hosts=("node001",)), "excludes node001"),
    ]
    slurm, _ = _harness()
    multi = slurm.SlurmJobSpec(name="multi", queue="gpu", group="acct", cpu_slots=4, memory_mb=1024,
                               walltime="00:10", stdout_path=cluster.root / "m.out", stderr_path=cluster.root / "m.err",
                               script_path=script, one_host=False, hosts=2, slots_per_host=2)
    cases.append((multi, "one node jobs only"))
    for job_spec, expected in cases:
        with pytest.raises(errors.InfrastructureError, match="held shim") as caught:
            sched.submit(job_spec)
        assert expected in str(caught.value)
    monkeypatch.setenv("HOLD_ALLOW_SHORT", "1")
    long_job = sched.submit(spec(cluster, script, walltime="03:00"))
    assert sched.wait(long_job, poll_seconds=0.05).state == "COMPLETED"
    # 2 h limit, 1 min used, 300 s margin: the step may use 1:54:00
    assert "--time=1:54:00" in cluster.calls("srun")[-1]
    monkeypatch.delenv("HOLD_ALLOW_SHORT")
    release = cluster.root / "RELEASE"
    release.touch()
    monkeypatch.setenv("HOLD_RELEASE", str(release))
    with pytest.raises(errors.InfrastructureError, match="release file"):
        sched.submit(spec(cluster, script))
    monkeypatch.delenv("HOLD_RELEASE")
    monkeypatch.setenv("HOLD_JOB", "9999")
    with pytest.raises(errors.InfrastructureError, match="unknown to Slurm"):
        sched.submit(spec(cluster, script))
    records = [path.name for path in Path(os.environ["HOLD_STATE_DIR"]).iterdir() if path.name.isdigit()]
    assert records == [long_job]  # only the accepted long job


def test_name_check_sees_active_shim_jobs(cluster):
    _, errors = _harness()
    sched = scheduler()
    sched.require_name_available("job-x")
    job_id = sched.submit(spec(cluster, cluster.script("n", "sleep 0.5"), name="job-x"))
    with pytest.raises(errors.InfrastructureError, match="already active: job-x"):
        sched.require_name_available("job-x")
    sched.wait(job_id, poll_seconds=0.05)
    sched.require_name_available("job-x")
    listing = tool("squeue", "--noheader", "--format=%j").stdout.split()
    assert listing == ["hold-job", "someone-else"]


def test_a_cancelled_job_reads_cancelled_even_when_its_script_exits_zero(cluster):
    # scancel of a batch job leaves it CANCELLED whatever the script does with
    # SIGTERM; the step's own record says COMPLETED 0:0 here
    script = cluster.script("graceful", "trap 'echo bye; exit 0' TERM\nsleep 60 & wait $!")
    sched = scheduler()
    job_id = sched.submit(spec(cluster, script))
    wait_state(job_id, "RUNNING")
    sched.cancel(job_id)
    result = sched.wait(job_id, poll_seconds=0.05)
    assert result.state == "CANCELLED" and result.exit_code == 1
    step = json.loads((cluster.state / "steps" / "0.json").read_text())
    assert (step["state"], step["exit"]) == ("COMPLETED", "0:0")
    assert (cluster.root / "run" / f"slurm.{job_id}.out").read_text() == "bye\n"


def test_the_supervisor_signals_a_step_that_scancel_did_not_reach(cluster):
    # a cancel record without the step's SIGTERM (scancel saw no step yet, or
    # it was interrupted): the supervisor sends SIGTERM itself, then SIGKILL
    marker = cluster.root / "term"
    script = cluster.script("late", f"trap 'echo term > {marker}; exit 143' TERM\nsleep 60 & wait $!")
    sched = scheduler()
    job_id = sched.submit(spec(cluster, script))
    wait_state(job_id, "RUNNING")
    heldslurm_record = heldslurm.Record(cluster.record(job_id))
    heldslurm_record.write("cancel.json", {"time": time.time(), "uid": os.getuid(), "signalled": None})
    result = sched.wait(job_id, poll_seconds=0.05)
    assert (result.state, result.exit_code) == ("CANCELLED", 143) and marker.read_text() == "term\n"
    assert [f"--signal=TERM", f"{HOLD}.0"] in cluster.calls("scancel") and not bare_hold_cancels(cluster)


@pytest.mark.parametrize("state, code, harness_exit", [
    ("OUT_OF_MEMORY", "0:125", 253), ("TIMEOUT", "0:15", 143), ("NODE_FAIL", "0:0", 1),
    ("CANCELLED", "0:9", 137), ("FAILED", "2:0", 2)])
def test_end_states_come_from_the_steps_accounting(cluster, state, code, harness_exit):
    (cluster.state / "force_state").write_text(f"{state}|{code}")
    sched = scheduler()
    job_id = sched.submit(spec(cluster, cluster.script("end", "true")))
    result = sched.wait(job_id, poll_seconds=0.05)
    assert (result.state, result.exit_code) == (state, harness_exit)
    accounting = tool("sacct", "--noheader", "--parsable2", "--allocations", f"--jobs={job_id}",
                      "--format=JobIDRaw,State%32,ExitCode")
    assert accounting.stdout == f"{job_id}|{state}|{code}\n"


def test_accounting_lag_reads_completing_then_the_final_state(cluster, monkeypatch):
    monkeypatch.setenv("FAKE_SACCT_LAG", "1.5")
    sched = scheduler()
    job_id = sched.submit(spec(cluster, cluster.script("lag", "exit 5")))
    states = []
    deadline = time.time() + 20
    while not (cluster.record(job_id) / "ended.json").exists() and time.time() < deadline:
        time.sleep(0.02)
    wait_state(job_id, "COMPLETING")
    # Slurm refuses to cancel a completing job; the step's end stands
    late = tool("scancel", job_id)
    assert late.returncode == 1 and "already completing or completed" in late.stderr
    result = sched.wait(job_id, poll_seconds=0.05, on_state=states.append)
    assert (result.state, result.exit_code) == ("FAILED", 5)
    assert not (cluster.record(job_id) / "cancel.json").exists()


def test_the_held_job_ending_mid_run_fails_the_job_and_new_submissions(cluster):
    _, errors = _harness()
    sched = scheduler()
    job_id = sched.submit(spec(cluster, cluster.script("doomed", "sleep 60")))
    wait_state(job_id, "RUNNING")
    # the held job ends (its release file, its time limit, a node failure):
    # Slurm ends its steps with it
    cluster.set_hold(state="COMPLETED")
    (cluster.state / "force_state").write_text("CANCELLED|0:9")
    os.killpg(json.loads((cluster.state / "steps" / "0.json").read_text())["pid"], signal.SIGKILL)
    result = sched.wait(job_id, poll_seconds=0.05)
    assert (result.state, result.exit_code) == ("CANCELLED", 137)
    with pytest.raises(errors.InfrastructureError, match="the held job 4242 is COMPLETED"):
        sched.submit(spec(cluster, cluster.script("next", "true")))


@pytest.mark.parametrize("flip, reason", [("1.0", ""), ("100", "the held job ended under the step")])
def test_an_early_completed_row_at_the_held_jobs_end_is_not_taken(cluster, monkeypatch, flip, reason):
    # seen live: the step of a held job that ends reads COMPLETED 0:0 for a
    # few seconds before its own CANCELLED 0:15; srun saw status 143
    monkeypatch.setenv("FAKE_SACCT_FLIP", flip)
    sched = scheduler()
    job_id = sched.submit(spec(cluster, cluster.script("ends", "sleep 60")))
    wait_state(job_id, "RUNNING")
    cluster.set_hold(state="COMPLETED")
    (cluster.state / "force_state").write_text("CANCELLED|0:15")
    os.killpg(json.loads((cluster.state / "steps" / "0.json").read_text())["pid"], signal.SIGTERM)
    result = sched.wait(job_id, poll_seconds=0.05)
    assert (result.state, result.exit_code) == ("CANCELLED", 143)
    final = json.loads((cluster.record(job_id) / "final.json").read_text())
    assert final["exit"] == "0:15" and reason in final["reason"]


def test_an_early_completed_row_waits_while_srun_saw_a_failure(cluster, monkeypatch):
    monkeypatch.setenv("FAKE_SACCT_FLIP", "1.0")
    sched = scheduler()
    job_id = sched.submit(spec(cluster, cluster.script("four", "exit 4")))
    result = sched.wait(job_id, poll_seconds=0.05)
    assert (result.state, result.exit_code) == ("FAILED", 4)


def test_the_step_limit_ends_before_the_held_job(cluster, monkeypatch):
    _, errors = _harness()
    sched = scheduler()
    cluster.set_hold(limit="01:00:00", run="00:40:00")  # 20 min left
    monkeypatch.setenv("HOLD_END_MARGIN", "600")
    with pytest.raises(errors.InfrastructureError, match="has 10:00 left before its end margin"):
        sched.submit(spec(cluster, cluster.script("t", "true"), walltime="00:15"))
    job_id = sched.submit(spec(cluster, cluster.script("t", "true"), walltime="00:10"))
    assert sched.wait(job_id, poll_seconds=0.05).state == "COMPLETED"
    assert "--time=10" in cluster.calls("srun")[-1]
    monkeypatch.setenv("HOLD_ALLOW_SHORT", "1")
    cut = sched.submit(spec(cluster, cluster.script("t", "true"), walltime="168:00"))
    assert sched.wait(cut, poll_seconds=0.05).state == "COMPLETED"
    assert "--time=10:00" in cluster.calls("srun")[-1]
    assert tool("scontrol", "show", "job", cut).stdout.split("TimeLimit=")[1].split()[0] == "10:00"
    # Slurm rounds a step's limit up to the minute, so the cut is floored: 9:30 usable gives 9:00
    cluster.set_hold(run="00:40:30")
    floored = sched.submit(spec(cluster, cluster.script("t", "true"), walltime="168:00"))
    assert sched.wait(floored, poll_seconds=0.05).state == "COMPLETED"
    assert "--time=9:00" in cluster.calls("srun")[-1]
    cluster.set_hold(run="00:59:30")
    with pytest.raises(errors.InfrastructureError, match="too little for a step"):
        sched.submit(spec(cluster, cluster.script("t", "true")))


def test_slurm_input_variables_of_the_submit_shell_do_not_reach_srun(cluster, monkeypatch):
    # as if the harness ran inside another allocation: its SLURM_* inputs
    # would steer srun (memory, overlap, the job id)
    for name, value in (("SLURM_JOB_ID", "123"), ("SLURM_MEM_PER_NODE", "999"), ("SLURM_OVERLAP", "1"),
                        ("SRUN_CPUS_PER_TASK", "7"), ("SLURM_CONF", "/etc/slurm/slurm.conf")):
        monkeypatch.setenv(name, value)
    script = cluster.script("env", 'echo "$SLURM_JOB_ID ${SLURM_MEM_PER_NODE:-unset} ${SLURM_OVERLAP:-unset} '
                                   '${SRUN_CPUS_PER_TASK:-unset} $SLURM_CONF $HELD_SHIM_JOB_ID"')
    sched = scheduler()
    job_id = sched.submit(spec(cluster, script))
    assert sched.wait(job_id, poll_seconds=0.05).state == "COMPLETED"
    out = (cluster.root / "run" / f"slurm.{job_id}.out").read_text().split()
    assert out == [HOLD, "unset", "unset", "unset", "/etc/slurm/slurm.conf", job_id]


def test_a_lost_supervisor_seen_from_another_login_node_decides_nothing(cluster, monkeypatch):
    monkeypatch.setenv("HOLD_QUEUE", "1")
    sched = scheduler()
    gate = cluster.root / "go"
    blocker = sched.submit(spec(cluster, cluster.script("hog", f"while [ ! -e {gate} ]; do sleep 0.05; done"),
                                name="hog", gpus=2))
    wait_state(blocker, "RUNNING")
    waiting = sched.submit(spec(cluster, cluster.script("later", "true"), name="later", gpus=2))
    record = cluster.record(waiting)
    deadline = time.time() + 10
    while not (record / "srun.json").exists() and time.time() < deadline:
        time.sleep(0.05)
    os.kill(json.loads((record / "supervisor.json").read_text())["pid"], signal.SIGKILL)
    launched = json.loads((record / "srun.json").read_text())
    (record / "srun.json").write_text(json.dumps({**launched, "host": "another-login-node"}))
    monkeypatch.setenv("HOLD_STALE_SECONDS", "0.3")
    time.sleep(0.5)
    wait_state(waiting, "PENDING")
    assert not (record / "final.json").exists()
    assert "another-login-node" in subprocess.run([sys.executable, str(SHIM), "jobs"], capture_output=True,
                                                  text=True).stdout
    os.kill(launched["pid"], signal.SIGTERM)  # the test's own cleanup of the orphaned srun
    gate.touch()
    assert sched.wait(blocker, poll_seconds=0.05).state == "COMPLETED"


# == guards ==================================================================


def test_scancel_never_reaches_the_held_job(cluster):
    for args, expected in (([HOLD], "held job"), ([f"{HOLD}.batch"], "held job"), ([f"{HOLD}.extern"], "held job"),
                           ([f"{HOLD}_1"], "held job"), ([f"00{HOLD}"], "held job"), ([f"0{HOLD}.batch"], "held job"),
                           (["-u", "someone"], "by filter"), (["--me"], "by filter"),
                           (["--name=hold-job"], "by filter"), (["--signal=TERM", HOLD], "held job"),
                           (["123", HOLD], "held job")):
        done = tool("scancel", *args)
        assert done.returncode == 1 and expected in done.stderr, args
    assert not cluster.calls("scancel")
    # a numbered step of the held job and other jobs pass through
    assert tool("scancel", f"{HOLD}.7", "555").returncode == 1  # the fake has no step 7
    assert cluster.calls("scancel") == [[f"{HOLD}.7", "555"]]
    # the hold stays protected without HOLD_JOB once a record names it
    sched = scheduler()
    job_id = sched.submit(spec(cluster, cluster.script("g", "true")))
    sched.wait(job_id, poll_seconds=0.05)
    env = {k: v for k, v in os.environ.items() if k != "HOLD_JOB"}
    assert tool("scancel", HOLD, env=env).returncode == 1
    assert cluster.hold()["state"] == "RUNNING" and not bare_hold_cancels(cluster)


def test_scontrol_guards_and_shows_shim_jobs(cluster):
    assert tool("scontrol", "update", f"JobId={HOLD}", "TimeLimit=1").returncode == 1
    assert tool("scontrol", "requeue", HOLD).returncode == 1
    assert tool("scontrol", "update", f"JobId=0{HOLD}", "TimeLimit=1").returncode == 1
    assert tool("scontrol", "show", "hostnames", "node[001-002]").stdout.split() == ["node001", "node002"]
    sched = scheduler()
    job_id = sched.submit(spec(cluster, cluster.script("s", "true")))
    sched.wait(job_id, poll_seconds=0.05)
    shown = tool("scontrol", "show", "job", job_id).stdout
    assert f"JobId={job_id}" in shown and "JobState=COMPLETED" in shown and f"HeldJob={HOLD}" in shown
    assert tool("scontrol", "hold", job_id).returncode == 1
    assert not [argv for argv in cluster.calls("scontrol") if argv and argv[0] in ("update", "requeue", "hold")]


def test_srun_attaches_to_a_running_shim_job_only(cluster):
    sched = scheduler()
    gate = cluster.root / "go"
    job_id = sched.submit(spec(cluster, cluster.script("w", f"while [ ! -e {gate} ]; do sleep 0.05; done")))
    wait_state(job_id, "RUNNING")
    probe = cluster.root / "probe.out"
    done = tool("srun", f"--jobid={job_id}", "--overlap", "--nodes=1", "--ntasks=1", f"--output={probe}",
                "/bin/sh", "-c", "echo attached $SLURM_JOB_ID")
    assert done.returncode == 0, done.stderr
    assert probe.read_text() == f"attached {HOLD}\n"
    assert cluster.calls("srun")[-1][0] == f"--jobid={HOLD}"
    gate.touch()
    sched.wait(job_id, poll_seconds=0.05)
    late = tool("srun", "--jobid", job_id, "true")
    assert late.returncode == 1 and "already completing or completed" in late.stderr
    unknown = tool("srun", f"--jobid={heldslurm.SHIM_BASE + 5}", "true")
    assert unknown.returncode == 1 and "Invalid job id" in unknown.stderr


def test_release_waits_for_active_shim_jobs(cluster, monkeypatch):
    release = cluster.root / "RELEASE"
    monkeypatch.setenv("HOLD_RELEASE", str(release))
    sched = scheduler()
    gate = cluster.root / "go"
    job_id = sched.submit(spec(cluster, cluster.script("r", f"while [ ! -e {gate} ]; do sleep 0.05; done")))
    wait_state(job_id, "RUNNING")
    command = [sys.executable, str(SHIM), "release"]
    refused = subprocess.run(command, capture_output=True, text=True)
    assert refused.returncode == 1 and job_id in refused.stderr and not release.exists()
    gate.touch()
    sched.wait(job_id, poll_seconds=0.05)
    done = subprocess.run(command, capture_output=True, text=True)
    assert done.returncode == 0 and release.exists()
    with pytest.raises(_harness()[1].InfrastructureError, match="release file"):
        sched.submit(spec(cluster, cluster.script("r2", "true")))


def test_supervisor_loss_reads_the_step_back_from_accounting(cluster, monkeypatch):
    gate = cluster.root / "go"
    sched = scheduler()
    job_id = sched.submit(spec(cluster, cluster.script("l", f"while [ ! -e {gate} ]; do sleep 0.05; done; exit 4")))
    wait_state(job_id, "RUNNING")
    record = cluster.record(job_id)
    os.kill(json.loads((record / "supervisor.json").read_text())["pid"], signal.SIGKILL)
    monkeypatch.setenv("HOLD_STALE_SECONDS", "0.3")
    time.sleep(0.5)
    wait_state(job_id, "RUNNING")  # srun lives on in its own session; accounting says RUNNING
    gate.touch()
    result = sched.wait(job_id, poll_seconds=0.05)
    assert (result.state, result.exit_code) == ("FAILED", 4)
    assert "supervisor lost" in json.loads((record / "final.json").read_text())["reason"]


def test_a_lost_supervisor_leaves_a_waiting_srun_pending(cluster, monkeypatch):
    monkeypatch.setenv("HOLD_QUEUE", "1")
    sched = scheduler()
    gate = cluster.root / "go"
    blocker = sched.submit(spec(cluster, cluster.script("hog", f"while [ ! -e {gate} ]; do sleep 0.05; done"),
                                name="hog", gpus=2))
    wait_state(blocker, "RUNNING")
    waiting = sched.submit(spec(cluster, cluster.script("later", "echo later"), name="later", gpus=2))
    deadline = time.time() + 10
    while not (cluster.record(waiting) / "srun.json").exists() and time.time() < deadline:
        time.sleep(0.05)
    time.sleep(0.3)
    os.kill(json.loads((cluster.record(waiting) / "supervisor.json").read_text())["pid"], signal.SIGKILL)
    monkeypatch.setenv("HOLD_STALE_SECONDS", "0.3")
    time.sleep(0.5)
    # its srun still waits for the GPUs on this host, so the job stays pending
    wait_state(waiting, "PENDING")
    gate.touch()
    result = sched.wait(waiting, poll_seconds=0.05)
    assert (result.state, result.exit_code) == ("COMPLETED", 0)
    assert (cluster.root / "run" / f"slurm.{waiting}.out").read_text() == "later\n"
    assert "supervisor lost" in json.loads((cluster.record(waiting) / "final.json").read_text())["reason"]
    assert sched.wait(blocker, poll_seconds=0.05).state == "COMPLETED"


def test_a_supervisor_error_never_ends_a_record_whose_srun_still_runs(tmp_path, monkeypatch):
    # e.g. shared storage failing a write: with srun alive the record stays
    # open (readers take the step's end from accounting once the heartbeat
    # stops); with srun gone it reads FAILED
    monkeypatch.setenv("HOLD_POLL_SECONDS", "0.05")
    for alive in (True, False):
        path = tmp_path / f"{heldslurm.SHIM_BASE + 1 + alive}"
        path.mkdir()
        process = subprocess.Popen(["sleep", "30" if alive else "0"])
        if not alive:
            process.wait()

        def broken(record, process=process):
            heldslurm.SRUN["process"] = process
            raise OSError("Stale file handle")

        monkeypatch.setattr(heldslurm, "supervise", broken)
        with pytest.raises(OSError):
            heldslurm.supervise_main(str(path))
        final = heldslurm.read_json(path / "final.json")
        if alive:
            assert final is None
            process.kill()
            process.wait()
        else:
            assert final["state"] == "FAILED" and "Stale file handle" in final["reason"]
        heldslurm.SRUN.clear()


def test_unreadable_records_read_as_a_transient_error_the_harness_retries(cluster):
    slurm, _ = _harness()
    sched = scheduler()
    job_id = sched.submit(spec(cluster, cluster.script("u", "exit 6")))
    sched.wait(job_id, poll_seconds=0.05)
    records = Path(os.environ["HOLD_STATE_DIR"])
    away = records.with_name("records-away")
    records.rename(away)
    done = tool("squeue", "--noheader", f"--jobs={job_id}", "--format=%i|%T")
    assert done.returncode == 1 and "Socket timed out" in done.stderr
    done = tool("sacct", "--noheader", "--parsable2", "--allocations", f"--jobs={job_id}",
                "--format=JobIDRaw,State%32,ExitCode")
    assert done.returncode == 1 and "Socket timed out" in done.stderr
    sleeps = []

    def sleeper(seconds):  # the storage comes back while the harness retries
        sleeps.append(seconds)
        if len(sleeps) == 2:
            away.rename(records)

    retrying = slurm.SlurmScheduler(**{f"{kind}_binary": str(HELD / "bin" / name) for kind, name in (
        ("submit", "sbatch"), ("status", "squeue"), ("cancel", "scancel"), ("accounting", "sacct"))},
        sleeper=sleeper)
    result = retrying.wait(job_id, poll_seconds=0.05)
    assert (result.state, result.exit_code) == ("FAILED", 6) and len(sleeps) >= 2


def test_the_supervisor_rides_out_slurm_timeouts(cluster):
    cluster.set_hold(state="PENDING")
    sched = scheduler()
    job_id = sched.submit(spec(cluster, cluster.script("t", "true")))
    wait_state(job_id, "PENDING")
    (cluster.state / "scontrol_fail").write_text("3")
    cluster.set_hold(state="RUNNING")
    assert sched.wait(job_id, poll_seconds=0.05).state == "COMPLETED"
    assert (cluster.state / "scontrol_fail").read_text() == "0"


# == plain Slurm without HOLD_JOB ===========================================


def test_without_hold_job_every_command_passes_through(cluster, monkeypatch):
    monkeypatch.delenv("HOLD_JOB")
    sched = scheduler()
    job_spec = spec(cluster, cluster.script("plain", "true"))
    assert sched.submit(job_spec) == "777"
    assert cluster.calls("sbatch") == [list(sched.render_submit(job_spec)[1:])]
    for name, args in (("squeue", ["--noheader", "--jobs=777", "--format=%i|%T"]),
                       ("sacct", ["--noheader", "--parsable2", "--allocations", "--jobs=777",
                                  "--format=JobIDRaw,State%32,ExitCode"]),
                       ("scancel", ["777"]), ("scontrol", ["show", "hostnames", "node001"]),
                       ("srun", ["--jobid=777", "--overlap", "true"])):
        tool(name, *args)
        assert cluster.calls(name)[-1] == args, name
    assert not Path(os.environ["HOLD_STATE_DIR"]).exists()


# == parsing =================================================================


@pytest.mark.parametrize("value, seconds", [("10", 600), ("4080", 244800), ("1:30", 90), ("02:00:00", 7200),
                                            ("4-00:00:00", 345600), ("1-2", 93600), ("1-02:03", 93780),
                                            ("UNLIMITED", None)])
def test_parse_duration(value, seconds):
    assert heldslurm.parse_duration(value) == seconds


def test_units_and_patterns():
    assert heldslurm.parse_memory_mb("524288M") == 524288 and heldslurm.parse_memory_mb("1600G") == 1638400
    assert heldslurm.parse_memory_mb("2048") == 2048 and heldslurm.parse_memory_mb("1T") == 1048576
    assert heldslurm.gpu_count("gpu:8", None) == 8 and heldslurm.gpu_count("gpu:h200:4", None) == 4
    assert heldslurm.gpu_count("none", None) == 0 and heldslurm.gpu_count(None, "type:2") == 2
    spec_value = {"job_id": "1000000042420001", "name": "run", "user": "op", "workdir": "/w"}
    assert heldslurm.expand_filename("/r/slurm.%j.out", spec_value, "node001.example", "") == "/r/slurm.1000000042420001.out"
    assert heldslurm.expand_filename("%x_%u_%N_%%.log", spec_value, "node001.example", "") == "/w/run_op_node001_%.log"
    assert heldslurm.expand_filename(None, spec_value, "n", "slurm-%j.out") == "/w/slurm-1000000042420001.out"
    assert heldslurm.STEP_RE.search("srun: launching StepId=4242.3 on host node001, 1 tasks: 0").groups() == (
        "4242.3", "node001")
    assert heldslurm.STEP_RE.search("srun: Step created for StepId=4242.4").group(1) == "4242.4"
    assert [heldslurm.exit_from_status(code) for code in (0, 3, -15, 137)] == ["0:0", "3:0", "0:15", "0:9"]


def test_sbatch_directives_and_cli(cluster, monkeypatch, tmp_path):
    script = tmp_path / "job.sh"
    script.write_text("#!/bin/bash\n#SBATCH --job-name=from-script\n#SBATCH -c 4 --mem=2G  # comment\n"
                      "#SBATCH --time=5\necho hi\n#SBATCH --gres=gpu:9\n")
    spec_value, body = heldslurm.build_spec(["--parsable", "-c", "2", str(script), "arg1"], HOLD)
    assert (spec_value["name"], spec_value["cpus"], spec_value["mem_mb"], spec_value["time_seconds"],
            spec_value["gpus"], spec_value["script_args"]) == ("from-script", 2, 2048, 300, 0, ["arg1"])
    assert body.startswith(b"#!/bin/bash")
    wrapped, body = heldslurm.build_spec(["--wrap", "echo wrapped", "-t", "1"], HOLD)
    assert body == b"#!/bin/sh\necho wrapped\n" and wrapped["name"] == "wrap"
    for bad, message in ((["--array=1-3", str(script)], "--array"), (["--dependency=afterok:1", str(script)],
                         "--dependency"), (["-W", str(script)], "-W"), (["--ntasks=2", str(script)], "one task")):
        with pytest.raises(heldslurm.ShimError, match=message):
            heldslurm.build_spec(bad, HOLD)
    done = tool("sbatch", "--test-only", "--wrap", "true")
    assert done.returncode == 0 and "would run as a step" in done.stderr
    done = tool("sbatch", "--parsable", f"--output={tmp_path / 'stdin.out'}", input_text="#!/bin/sh\necho from-stdin\n")
    assert done.returncode == 0 and heldslurm.is_shim_id(done.stdout.strip())
    done = tool("sbatch", input_text="echo no shebang\n")
    assert done.returncode == 1 and "does not look like a batch script" in done.stderr


def test_listing_tools_render_shim_jobs(cluster):
    sched = scheduler()
    gate = cluster.root / "go"
    job_id = sched.submit(spec(cluster, cluster.script("v", f"while [ ! -e {gate} ]; do sleep 0.05; done"),
                               name="viewed"))
    wait_state(job_id, "RUNNING")
    table = tool("squeue", f"--jobs={job_id}").stdout.splitlines()
    assert table[0].split() == ["JOBID", "PARTITION", "NAME", "USER", "ST", "TIME", "NODES", "NODELIST(REASON)"]
    assert table[1].split()[0] == job_id and table[1].split()[4] == "R" and table[1].split()[-1] == "node001"
    listed = tool("squeue", "--noheader", "--format=%i %j %T").stdout.splitlines()
    assert f"{job_id} viewed RUNNING" in listed
    assert tool("squeue", "--noheader", "--steps", "--format=%i").stdout == ""
    gate.touch()
    sched.wait(job_id, poll_seconds=0.05)
    rows = tool("sacct", f"--jobs={job_id},555", "--format=JobID,JobName,State,ExitCode", "--parsable2").stdout
    assert rows.splitlines() == ["JobID|JobName|State|ExitCode", f"{job_id}|viewed|COMPLETED|0:0"] or \
        rows.splitlines()[-1] == f"{job_id}|viewed|COMPLETED|0:0"
    assert [f"--format=JobID,JobName,State,ExitCode", "--parsable2", "--jobs=555"] in cluster.calls("sacct")
    jobs = subprocess.run([sys.executable, str(SHIM), "jobs"], capture_output=True, text=True).stdout
    assert job_id in jobs and "COMPLETED" in jobs and f"{HOLD}.0" in jobs


# == files and profile =======================================================


def test_wrappers_are_executable_and_name_their_tool():
    for name in TOOLS:
        path = HELD / "bin" / name
        assert path.stat().st_mode & stat.S_IXUSR, name
        text = path.read_text()
        assert text.startswith("#!/usr/bin/env bash\n") and f'heldslurm.py" {name} "$@"' in text
        assert subprocess.run(["bash", "-n", str(path)]).returncode == 0
    assert SHIM.stat().st_mode & stat.S_IXUSR
    # the shim runs on the login node's own Python 3.9: nothing newer in its syntax
    import ast
    tree = ast.parse(SHIM.read_text(), feature_version=(3, 9))
    assert not [node for node in ast.walk(tree) if type(node).__name__ in ("Match", "TryStar")]


def test_the_profile_template_accepts_the_shim_binaries():
    if str(HARNESS_SRC) not in sys.path:
        sys.path.insert(0, str(HARNESS_SRC))
    try:
        from rsi_harness.cluster import config
    except Exception as error:  # noqa: BLE001
        pytest.skip(f"the bundled harness is not importable here: {error}")
    raw = tomllib.loads(PROFILE.read_text())
    for key, name in (("submit_binary", "sbatch"), ("status_binary", "squeue"), ("accounting_binary", "sacct"),
                      ("control_binary", "scontrol"), ("cancel_binary", "scancel"), ("remote_binary", "srun")):
        assert raw["scheduler"][key] == name
        raw["scheduler"][key] = str(HELD / "bin" / name)
    profile = config.ClusterProfile.model_validate(raw | {"owner": "operator"})
    assert profile.scheduler.remote_binary.endswith("/held/bin/srun")
    assert "--overlap" in profile.scheduler.remote_args
