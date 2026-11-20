#!/usr/bin/env python3
"""Broker smoke through the public sandbox client API only (M1 rig).

Runs against a rig broker endpoint (``endpoint.env`` of ``broker.py``) and
uses nothing but ``rsi_sandbox_client.SandboxClient`` from the endpoint's
``RSI_SANDBOX_PYTHONPATH``, as the d153 backend (WP2) will. Standard
library only.

Checks, on one SWE-bench Verified image and one Terminal-Bench 2.1 image
(``pins.json``): pull (template build or reuse), env ready with network
``none`` and the d153 shape (4 vCPU, 8192 MiB), exec with separate stdout
and stderr, the 64 KiB argv plus env cap (at and over), the timeout
return code, copy in and copy out, a blocked network probe, a ``public``
probe on the TB2.1 image, then destroy and an empty env list.

Known 6ff60ae limits, recorded as they show up so WP2 can handle them:
B1 a fresh image handle per pull, held until ``image_release`` (cap
max(64, 2 x max_envs_live) handles per session); B2 ``image_pull``
refused with ``quota`` above ``max_jobs_running`` running jobs; B3 ``busy``
on any request when the request queue is full or an active slot is not
free within 10 s (``--b3``, against a broker started with tiny request
slots).
"""

from __future__ import annotations

import argparse
import concurrent.futures as futures
import hashlib
import io
import os
import re
import sys
import tarfile
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from common import PINS, Results, log  # noqa: E402

MIB = 1024 * 1024


def client_module():
    path = os.environ.get("RSI_SANDBOX_PYTHONPATH")
    if not path:
        raise SystemExit("RSI_SANDBOX_PYTHONPATH is not set (source the broker's endpoint.env)")
    sys.path.insert(0, path)
    import rsi_sandbox_client  # noqa: E402

    return rsi_sandbox_client


def spec(handle, network, lifetime=3000):
    shape = PINS["shape"]
    return {
        "version": 1,
        "network": network,
        "lifetime_sec": lifetime,
        "disk_mb": 20480,
        "services": {
            "main": {
                "image": handle,
                "command": ["sleep", "infinity"],
                "cpus": shape["cpus"],
                "memory_mb": shape["memory_mb"],
            }
        },
    }


def error_view(error):
    return {
        "type": type(error).__name__,
        "code": getattr(error, "code", None),
        "field": getattr(error, "field", None),
        "message": str(error)[:300],
    }


class Smoke:
    def __init__(self, wire, results: Results, out_dir: Path):
        self.wire = wire
        self.client = wire.SandboxClient()
        self.results = results
        self.out = out_dir
        self.envs: list[str] = []
        self.handles: list[str] = []

    # Helpers.
    def pull(self, ref, request_id=None):
        job = self.client.image_pull(ref, "missing", request_id)
        logs = []
        started = time.monotonic()
        view = self.client.follow_job(job, on_log=logs.append)
        view["seconds"] = round(time.monotonic() - started, 1)
        view["log_text"] = "".join(logs)
        return job, view

    def ready(self, handle, network):
        created = self.client.env_create(spec(handle, network))
        env_id = created["env_id"]
        self.envs.append(env_id)
        started = time.monotonic()
        self.client.env_start(env_id, 600)
        status = self.client.wait_env(env_id, 600)
        return env_id, status, round(time.monotonic() - started, 1)

    def run(self, env_id, argv, *, timeout=None, env=None, cwd=None, user=None):
        exec_id = self.client.exec_start(
            env_id, "main", argv, cwd=cwd, env=env, user=user, timeout_sec=timeout,
            merge_stderr=False,
        )
        out, err = [], []
        view = self.client.follow_exec(
            exec_id, on_output=lambda name, data: (out if name == "stdout" else err).append(data)
        )
        view["stdout"] = b"".join(out)
        view["stderr"] = b"".join(err)
        return view

    def sh(self, env_id, script, **options):
        return self.run(env_id, ["/bin/sh", "-c", script], **options)

    # Checks.
    def capabilities(self):
        caps = self.client.capabilities()
        keep = {k: caps.get(k) for k in ("version", "versions", "phase")}
        envs = caps.get("environments") or {}
        keep["environments"] = {
            k: envs.get(k)
            for k in ("network", "cpus_per_container", "memory_mb_per_container",
                      "max_envs_live", "max_jobs_running", "max_exec_output_bytes")
            if k in envs
        }
        self.results.add("capabilities", True, **keep)
        return caps

    def b2_burst(self, ref, count=6):
        """B2: concurrent pulls above max_jobs_running."""
        barrier = threading.Barrier(count)

        def one(index):
            barrier.wait()
            try:
                return ("job", self.client.image_pull(ref, "missing", f"b2-{index}-{time.time_ns()}"))
            except Exception as error:  # noqa: BLE001
                return ("error", error_view(error))

        with futures.ThreadPoolExecutor(count) as pool:
            outcomes = list(pool.map(one, range(count)))
        jobs = [value for kind, value in outcomes if kind == "job"]
        refused = [value for kind, value in outcomes if kind == "error"]
        views = []
        for job in jobs:
            logs = []
            view = self.client.follow_job(job, on_log=logs.append)
            text = "".join(logs)
            views.append({"state": view["state"], "handle": ((view.get("result") or {}).get("image") or {}).get("handle"),
                          "built": "building template" in text, "head": text[:600], "log": text[-2000:]})
        handles = [v["handle"] for v in views if v["handle"]]
        self.handles.extend(handles)
        self.results.add(
            "B2 pulls above max_jobs_running", None,
            accepted=len(jobs), refused=refused, states=[v["state"] for v in views],
            note="a refused pull is SandboxError quota at admission; WP2 must retry it before any NEL clock",
        )
        built = [v for v in views if v["built"]]
        template = None
        for v in views:
            match = re.search(r"e2b template (\S+) for", v["head"])
            if match:
                template = match.group(1)
        return handles, {"template": template, "built_here": bool(built),
                         "log_head": views[0]["head"] if views else "",
                         "build_log_tail": built[0]["log"][-1500:] if built else ""}

    def b1_handles(self, ref):
        """B1: every pull mints a handle until released; the cap per session."""
        listing = self.client.image_list()
        before = len(listing.get("images", listing) if isinstance(listing, dict) else listing)
        minted = []
        refusal = None
        started = time.monotonic()
        for index in range(80):
            try:
                job, view = self.pull(ref, f"b1-{index}-{time.time_ns()}")
            except Exception as error:  # noqa: BLE001
                refusal = {"at_pull": index + 1, **error_view(error)}
                break
            handle = ((view.get("result") or {}).get("image") or {}).get("handle")
            if view["state"] != "succeeded" or not handle:
                refusal = {"at_pull": index + 1, "state": view["state"], "error": view.get("error")}
                break
            minted.append(handle)
        self.handles.extend(minted)
        listing = self.client.image_list()
        images = listing.get("images", listing) if isinstance(listing, dict) else listing
        self.results.add(
            "B1 handles per pull and the session cap", None,
            handles_before=before, minted=len(minted), distinct=len(set(minted)),
            listed=len(images), refusal=refusal, seconds=round(time.monotonic() - started, 1),
            note="handles stay until image_release; WP2 reference counts pulls and releases them",
        )

    def release_all(self, keep=()):
        released, refused = 0, []
        listing = self.client.image_list()
        images = listing.get("images", listing) if isinstance(listing, dict) else listing
        for image in images:
            handle = image.get("handle") if isinstance(image, dict) else image
            if handle in keep:
                continue
            try:
                self.client.image_release(handle)
                released += 1
            except Exception as error:  # noqa: BLE001
                refused.append({"handle": handle, **error_view(error)})
        return released, refused

    def env_checks(self, label, handle, *, python):
        env_id, status, seconds = self.ready(handle, "none")
        self.results.add(f"{label}: ready network none", status.get("state") == "ready",
                         env_id=env_id, state=status.get("state"), seconds=seconds)
        shape = self.sh(env_id, "nproc; awk '/MemTotal/{print $2}' /proc/meminfo; id -un; uname -m")
        lines = shape["stdout"].decode().split()
        cpus = int(lines[0]) if lines else 0
        mem_kib = int(lines[1]) if len(lines) > 1 else 0
        self.results.add(f"{label}: shape 4 vCPU 8 GiB", cpus == 4 and 7.0 * MIB <= mem_kib <= 8.5 * MIB,
                         nproc=cpus, mem_total_kib=mem_kib, user=lines[2:3], arch=lines[3:4])
        streams = self.sh(env_id, "echo out-line; echo err-line >&2; exit 3")
        self.results.add(f"{label}: separate stdout and stderr",
                         streams["stdout"] == b"out-line\n" and streams["stderr"] == b"err-line\n"
                         and streams.get("exit_code") == 3,
                         stdout=streams["stdout"].decode(), stderr=streams["stderr"].decode(),
                         exit_code=streams.get("exit_code"), state=streams.get("state"))
        # 64 KiB of argv plus env, counted as the broker counts it
        # (sandbox_exec.py bounded_command: argv bytes plus key and value
        # bytes). The payload is $0 of ``sh -c``.
        fixed = ["/bin/sh", "-c", 'printf %s "$0" | wc -c']
        used = sum(len(item.encode()) for item in fixed) + len("PAD") + len("y")
        payload = "a" * (64 * 1024 - used)
        at_cap = self.run(env_id, fixed + [payload], env={"PAD": "y"})
        total = used + len(payload)
        self.results.add(f"{label}: argv plus env of exactly 64 KiB accepted",
                         total == 64 * 1024 and at_cap.get("exit_code") == 0
                         and at_cap["stdout"].strip() == str(len(payload)).encode(),
                         bytes=total, stdout=at_cap["stdout"].decode().strip())
        try:
            self.client.exec_start(env_id, "main", fixed + [payload + "a"], env={"PAD": "y"})
            over = {"accepted": True}
        except Exception as error:  # noqa: BLE001
            over = error_view(error)
        self.results.add(f"{label}: argv plus env of 64 KiB plus 1 refused", over.get("code") == "quota",
                         bytes=total + 1, **over)
        timed = self.run(env_id, ["sleep", "30"], timeout=2)
        self.results.add(f"{label}: timeout return code", timed.get("state") == "timed_out",
                         state=timed.get("state"), exit_code=timed.get("exit_code"),
                         note="the broker reports state timed_out with the signal exit code; NEL's ECS exec server reports rc 124 (WP2 maps)")
        # copy in: a tar staged with stage_put, then read back with cat.
        data = os.urandom(200_000)
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w", format=tarfile.PAX_FORMAT) as archive:
            info = tarfile.TarInfo("rig/blob.bin")
            info.size = len(data)
            info.mode = 0o644
            archive.addfile(info, io.BytesIO(data))
        staged = self.client.upload_stage(buffer.getvalue())
        self.client.copy_in(env_id, "main", "/tmp", staged["stage_id"])
        digest = self.sh(env_id, "sha256sum /tmp/rig/blob.bin | cut -d' ' -f1")
        self.results.add(f"{label}: copy in", digest["stdout"].decode().strip() == hashlib.sha256(data).hexdigest(),
                         bytes=len(data))
        out = self.client.copy_out(env_id, "main", "/tmp/rig", 64 * MIB)
        sink = io.BytesIO()
        self.client.download_stage(out["stage_id"], sink)
        names = {}
        with tarfile.open(fileobj=io.BytesIO(sink.getvalue())) as archive:
            for member in archive.getmembers():
                if member.isfile():
                    names[member.name] = hashlib.sha256(archive.extractfile(member).read()).hexdigest()
        self.results.add(f"{label}: copy out",
                         hashlib.sha256(data).hexdigest() in names.values(),
                         members=sorted(names), copy_out={k: v for k, v in out.items() if k != "stage_id"})
        probe = self.sh(
            env_id,
            "getent hosts example.com >/dev/null 2>&1 && echo dns; "
            "timeout 8 bash -c 'exec 3<>/dev/tcp/1.1.1.1/80 && printf \"GET / HTTP/1.0\\r\\nHost: x\\r\\n\\r\\n\" >&3 "
            "&& head -c 4 <&3' 2>/dev/null | grep -q HTTP && echo http; true",
        )
        self.results.add(f"{label}: network none probe blocked", probe["stdout"] == b"",
                         stdout=probe["stdout"].decode(), stderr=probe["stderr"].decode()[-300:])
        if python:
            env_probe = self.sh(env_id, "command -v python3.11; ls /opt/miniconda3/bin/python3.11 2>/dev/null; echo PATH=$PATH")
            self.results.add(f"{label}: python3.11 and image PATH", None,
                             stdout=env_probe["stdout"].decode().strip())
        return env_id

    def public_probe(self, handle):
        env_id, status, seconds = self.ready(handle, "public")
        probe = self.sh(
            env_id,
            "timeout 10 bash -c 'exec 3<>/dev/tcp/1.1.1.1/80 && printf \"GET / HTTP/1.0\\r\\nHost: x\\r\\n\\r\\n\" >&3 "
            "&& head -c 4 <&3' 2>/dev/null; echo",
        )
        self.results.add("tb: public network reaches the internet", probe["stdout"].startswith(b"HTTP"),
                         state=status.get("state"), stdout=probe["stdout"].decode().strip())
        return env_id

    def destroy_all(self):
        for env_id in list(self.envs):
            try:
                self.client.env_destroy(env_id)
            except Exception as error:  # noqa: BLE001
                self.results.add("env_destroy", False, env_id=env_id, **error_view(error))
        listing = self.client.env_list()
        envs = listing.get("envs", listing) if isinstance(listing, dict) else listing
        live = [e for e in envs if (e.get("state") if isinstance(e, dict) else None) not in ("removed",)]
        self.results.add("envs destroyed and listed empty", not live, listed=envs)

    # B3.
    def b3(self, handle):
        """Against a broker with request_slots_active=1, request_slots_queued=1."""
        env_id, status, _ = self.ready(handle, "none")
        self.sh(env_id, "head -c 300000000 /dev/urandom > /tmp/big.bin; mkdir -p /tmp/bigdir; mv /tmp/big.bin /tmp/bigdir/")
        outcomes = []

        def slow():
            started = time.monotonic()
            try:
                out = self.client.copy_out(env_id, "main", "/tmp/bigdir", 1024 * MIB)
                return ("copy_out", round(time.monotonic() - started, 1), {k: v for k, v in out.items() if k != "stage_id"})
            except Exception as error:  # noqa: BLE001
                return ("copy_out", round(time.monotonic() - started, 1), error_view(error))

        def quick(index):
            time.sleep(0.3 + 0.05 * index)
            started = time.monotonic()
            try:
                exec_id = self.client.exec_start(env_id, "main", ["true"])
                return ("exec_start", round(time.monotonic() - started, 1), {"exec_id": exec_id})
            except Exception as error:  # noqa: BLE001
                return ("exec_start", round(time.monotonic() - started, 1), error_view(error))

        with futures.ThreadPoolExecutor(4) as pool:
            jobs = [pool.submit(slow)] + [pool.submit(quick, i) for i in range(3)]
            outcomes = [job.result() for job in jobs]
        busy = [o for o in outcomes if isinstance(o[2], dict) and o[2].get("code") == "busy"]
        self.results.add(
            "B3 busy on exec under a full request queue", None,
            outcomes=outcomes, busy=len(busy),
            note="busy is SandboxError code busy (HTTP 409): 'queue is full' at once, or 'queue wait expired' after 10 s; WP2 replays the same request id",
        )


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", required=True, help="output directory")
    parser.add_argument("--b3", action="store_true", help="only the B3 probe (tiny slot broker)")
    parser.add_argument("--skip-b1", action="store_true")
    args = parser.parse_args(argv)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    wire = client_module()
    results = Results(out / ("b3.json" if args.b3 else "smoke.json"))
    smoke = Smoke(wire, results, out)
    try:
        smoke.capabilities()
        swe_ref, tb_ref = PINS["images"]["swe"]["ref"], PINS["images"]["tb"]["ref"]
        if args.b3:
            _, view = smoke.pull(tb_ref)
            handle = view["result"]["image"]["handle"]
            smoke.handles.append(handle)
            smoke.b3(handle)
            return 0
        tb_handles, tb_template = smoke.b2_burst(tb_ref)
        results.add("tb: pull", bool(tb_handles), ref=tb_ref, **tb_template)
        _, swe_view = smoke.pull(swe_ref)
        swe_handle = ((swe_view.get("result") or {}).get("image") or {}).get("handle")
        match = re.search(r"e2b template (\S+) for", swe_view["log_text"])
        results.add("swe: pull", swe_view["state"] == "succeeded", ref=swe_ref,
                    template=match.group(1) if match else None, seconds=swe_view["seconds"],
                    built_here="building template" in swe_view["log_text"],
                    log_head=swe_view["log_text"][:600], log_tail=swe_view["log_text"][-1500:])
        smoke.handles.append(swe_handle)
        if not args.skip_b1:
            smoke.b1_handles(tb_ref)
        released, refused = smoke.release_all(keep={swe_handle, tb_handles[0]})
        results.add("image_release of spare handles", not refused, released=released, refused=refused)
        smoke.env_checks("swe", swe_handle, python=True)
        smoke.env_checks("tb", tb_handles[0], python=False)
        smoke.public_probe(tb_handles[0])
        # A handle used by a live env cannot be released (B1 tolerance rule).
        try:
            smoke.client.image_release(swe_handle)
            in_use = {"released": True}
        except Exception as error:  # noqa: BLE001
            in_use = error_view(error)
        results.add("image_release refused while an env uses the handle", in_use.get("code") == "busy", **in_use)
    except Exception as error:  # noqa: BLE001
        results.add("smoke aborted", False, **error_view(error))
    finally:
        try:
            smoke.destroy_all()
            released, refused = smoke.release_all()
            results.add("all handles released at the end", not refused, released=released, refused=refused)
        except Exception as error:  # noqa: BLE001
            results.add("final cleanup", False, **error_view(error))
    log(f"smoke done: {len(results.failed)} failed: {results.failed}")
    return 1 if results.failed else 0


if __name__ == "__main__":
    sys.exit(main())
