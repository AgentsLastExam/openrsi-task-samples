#!/usr/bin/env python3
"""Apptainer helper for local container checks without network (M1 rig).

For WP4 (layer deltas) and WP5 (mirror checks) on the cluster, where there
is no Docker and no root:

``build --ref REGISTRY/NAME@sha256:DIGEST``
    builds a SIF from an image pinned by digest (tags are refused) into
    ``<work>/sif/``, with Apptainer's cache and temp directories in the work
    directory, and records its sha256, size and the Apptainer version.
``run --sif FILE [--bind SRC:DST[:ro]] [--writable-tmpfs] -- CMD ...``
    runs CMD in the SIF with ``--containall --cleanenv --no-home`` and the
    network isolation that works unprivileged on this host (``probe``
    decides; ``--net-mode`` forces one).
``probe [--sif FILE]``
    tries each isolation variant, reports which start at all and whether
    the network inside is really cut (interfaces seen, a TCP connect to a
    public address), and writes the report to ``<work>/sif/net-probe.json``.

Standard library only; uses the ``apptainer`` binary on PATH and, for the
``unshare`` variant, util-linux ``unshare``.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from common import load_site, log, require, sha256_file, stamp, write_json  # noqa: E402

DIGEST_REF = re.compile(r"^[a-z0-9.\-]+(:[0-9]+)?/[a-z0-9._/\-]+@sha256:[0-9a-f]{64}$")
COMMON = ["--containall", "--cleanenv", "--no-home"]
# Each variant: (name, argv prefix before "apptainer exec ...", extra exec flags)
VARIANTS = {
    "net-none": ([], ["--net", "--network", "none"]),
    "userns-net-none": ([], ["--userns", "--net", "--network", "none"]),
    "fakeroot-net-none": ([], ["--fakeroot", "--net", "--network", "none"]),
    "unshare": (["unshare", "--user", "--map-root-user", "--net"], []),
    "unshare-userns": (["unshare", "--user", "--map-root-user", "--net"], ["--userns"]),
    "plain": ([], []),
}
PROBE_SCRIPT = (
    # /proc/net/dev is per network namespace (/sys/class/net is the host's)
    "sed -n 's/^ *\\([^:]*\\):.*/if:\\1/p' /proc/net/dev; "
    "if command -v python3 >/dev/null; then python3 -c \""
    "import socket\n"
    "s=socket.socket(); s.settimeout(5)\n"
    "try:\n s.connect(('1.1.1.1',80)); print('connect:ok')\n"
    "except OSError as e:\n print('connect:fail', e.errno)\n\"; "
    "else (exec 3<>/dev/tcp/1.1.1.1/80 && echo connect:ok) 2>/dev/null || echo connect:fail; fi"
)


def work() -> Path:
    return Path(require(load_site(), "D153_M1_WORKDIR"))


def apptainer_env() -> dict[str, str]:
    base = work()
    cache, tmp = base / "cache" / "apptainer", base / "tmp" / "apptainer"
    cache.mkdir(parents=True, exist_ok=True)
    tmp.mkdir(parents=True, exist_ok=True)
    return dict(os.environ, APPTAINER_CACHEDIR=str(cache), APPTAINER_TMPDIR=str(tmp))


def sif_path(ref: str) -> Path:
    name, _, digest = ref.partition("@sha256:")
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", name)
    return work() / "sif" / f"{safe}@{digest[:16]}.sif"


def build(ref: str, force: bool = False) -> dict:
    if not DIGEST_REF.match(ref):
        raise SystemExit(f"refusing {ref!r}: pin the image by digest (registry/name@sha256:...)")
    target = sif_path(ref)
    target.parent.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    if force or not target.exists():
        tmp = target.with_suffix(".sif.part")
        tmp.unlink(missing_ok=True)
        log(f"apptainer build {tmp} docker://{ref}")
        subprocess.run(["apptainer", "build", "--force", str(tmp), f"docker://{ref}"],
                       check=True, env=apptainer_env())
        os.replace(tmp, target)
    version = subprocess.run(["apptainer", "--version"], capture_output=True, text=True).stdout.strip()
    record = {"ref": ref, "sif": str(target), "sha256": sha256_file(target),
              "bytes": target.stat().st_size, "apptainer": version,
              "seconds": round(time.monotonic() - started, 1), "at": stamp()}
    write_json(target.with_suffix(".json"), record)
    return record


def exec_argv(mode: str, sif: str, command: list[str], binds=(), writable_tmpfs=False, pwd=None) -> list[str]:
    prefix, flags = VARIANTS[mode]
    argv = [*prefix, "apptainer", "exec", *COMMON, *flags]
    if writable_tmpfs:
        argv.append("--writable-tmpfs")
    for bind in binds:
        argv += ["--bind", bind]
    if pwd:
        argv += ["--pwd", pwd]
    return argv + [sif, *command]


def probe(sif: str | None) -> dict:
    if sif is None:
        # python:3.13-slim-bookworm, the digest the harness's live E2B test pins
        sif = str(build(os.environ.get("D153_M1_PROBE_REF") or
                        "docker.io/library/python@sha256:"
                        "2325bb286ec344af3e5898cc224b5844e2707ac6e26b1632516fd3edc84a5e26")["sif"])
    report = {"sif": sif, "host": os.uname().nodename, "at": stamp(), "variants": {}}
    report["apptainer"] = subprocess.run(["apptainer", "--version"], capture_output=True, text=True).stdout.strip()
    report["unprivileged_userns_clone"] = Path("/proc/sys/user/max_user_namespaces").read_text().strip() \
        if Path("/proc/sys/user/max_user_namespaces").exists() else None
    for mode in VARIANTS:
        if VARIANTS[mode][0] and shutil.which(VARIANTS[mode][0][0]) is None:
            report["variants"][mode] = {"starts": False, "error": "unshare not found"}
            continue
        argv = exec_argv(mode, sif, ["/bin/sh", "-c", PROBE_SCRIPT], pwd="/")
        result = subprocess.run(argv, capture_output=True, text=True, env=apptainer_env(), timeout=120)
        lines = result.stdout.split()
        interfaces = [line[3:] for line in lines if line.startswith("if:")]
        connect = next((line for line in result.stdout.splitlines() if line.startswith("connect:")), None)
        report["variants"][mode] = {
            "argv": argv[:-4] + ["<sif>", "<probe>"],
            "note": "interfaces from /proc/net/dev inside the container",
            "starts": result.returncode == 0 and connect is not None,
            "rc": result.returncode, "interfaces": interfaces, "connect": connect,
            "isolated": result.returncode == 0 and connect is not None and connect.startswith("connect:fail")
            and set(interfaces) <= {"lo"},
            "stderr_tail": result.stderr.strip()[-400:],
        }
        log(f"probe {mode}: {json.dumps(report['variants'][mode])[:300]}")
    usable = [m for m, v in report["variants"].items() if v.get("isolated")]
    report["isolating_variants"] = usable
    report["chosen"] = usable[0] if usable else None
    write_json(work() / "sif" / "net-probe.json", report)
    return report


def run(args) -> int:
    mode = args.net_mode
    if mode == "auto":
        report_path = work() / "sif" / "net-probe.json"
        if not report_path.exists():
            raise SystemExit("no probe report yet: run `apptainer_sif.py probe` first or pass --net-mode")
        mode = json.loads(report_path.read_text()).get("chosen")
        if not mode:
            raise SystemExit("no unprivileged network isolation works on this host (see net-probe.json)")
    if mode == "plain":
        raise SystemExit("refusing to run without network isolation")
    argv = exec_argv(mode, args.sif, args.command, args.bind or (), args.writable_tmpfs, args.pwd)
    return subprocess.run(argv, env=apptainer_env()).returncode


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("build")
    p.add_argument("--ref", required=True)
    p.add_argument("--force", action="store_true")
    p = sub.add_parser("probe")
    p.add_argument("--sif")
    p = sub.add_parser("run")
    p.add_argument("--sif", required=True)
    p.add_argument("--net-mode", default="auto", choices=["auto", *VARIANTS])
    p.add_argument("--bind", action="append")
    p.add_argument("--pwd")
    p.add_argument("--writable-tmpfs", action="store_true")
    p.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    if args.cmd == "build":
        print(json.dumps(build(args.ref, args.force), indent=1))
        return 0
    if args.cmd == "probe":
        report = probe(args.sif)
        print(json.dumps({k: report[k] for k in ("apptainer", "isolating_variants", "chosen")}))
        return 0 if report["chosen"] else 1
    if args.command and args.command[0] == "--":
        args.command = args.command[1:]
    return run(args)


if __name__ == "__main__":
    sys.exit(main())
