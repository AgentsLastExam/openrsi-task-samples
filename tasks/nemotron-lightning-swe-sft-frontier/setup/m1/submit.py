#!/usr/bin/env python3
"""Submit one M1 rig job (login node). Account, partition, optional GPU
slice, CPUs, memory and time come from the site file; ``--test-only``
asks Slurm whether it would accept the job without queuing it.

The job is CPU only. When the partition refuses jobs without a GPU, set
``D153_M1_GRES`` to the smallest slice it accepts: the job clears
``CUDA_VISIBLE_DEVICES`` and never uses it.
"""

from __future__ import annotations

import argparse
import shlex
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from common import load_site, log, require  # noqa: E402


def script(site: dict[str, str], job_args: str) -> str:
    work = require(site, "D153_M1_WORKDIR")
    lines = [
        "#!/bin/bash",
        f"#SBATCH -A {require(site, 'D153_M1_ACCOUNT')}",
        f"#SBATCH -p {require(site, 'D153_M1_PARTITION')}",
        f"#SBATCH --cpus-per-task={site.get('D153_M1_CPUS') or 2}",
        f"#SBATCH --mem={site.get('D153_M1_MEM') or '32G'}",
        f"#SBATCH --time={site.get('D153_M1_TIME') or '2:00:00'}",
        "#SBATCH --job-name=d153-m1",
        f"#SBATCH --output={work}/logs/slurm-%j.out",
    ]
    if site.get("D153_M1_GRES"):
        lines.append(f"#SBATCH --gres={site['D153_M1_GRES']}")
    lines += [
        "set -u",
        "export CUDA_VISIBLE_DEVICES=",
        f"cd {shlex.quote(str(HERE))}",
        f"exec {shlex.quote(sys.executable)} job.py {job_args}",
    ]
    return "\n".join(lines) + "\n"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--test-only", action="store_true")
    parser.add_argument("job_args", nargs=argparse.REMAINDER, help="arguments for job.py")
    args = parser.parse_args(argv)
    site = load_site()
    job_args = " ".join(shlex.quote(a) for a in args.job_args if a != "--")
    text = script(site, job_args)
    work = Path(require(site, "D153_M1_WORKDIR"))
    (work / "logs").mkdir(parents=True, exist_ok=True)
    path = work / "logs" / "last-job.sbatch"
    path.write_text(text)
    argv_s = ["sbatch"] + (["--test-only"] if args.test_only else []) + [str(path)]
    log("$ " + " ".join(argv_s))
    result = subprocess.run(argv_s, capture_output=True, text=True)
    sys.stdout.write(result.stdout)
    sys.stderr.write(result.stderr)
    return result.returncode


if __name__ == "__main__":
    sys.exit(main())
