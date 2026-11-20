#!/usr/bin/env python3
"""An E2B broker rig on the operator host (WP-v3-7 of V3_PLAN.md after the
owner's decision of 2026-11-06 to move every sandbox back to E2B): the
bundled RSI-Harness's own sandbox broker over E2B, in this process, wired as
``setup/daytona_rig.py`` wires it for Daytona (the cluster adapter's grant,
the run lease, ``ClusterSandbox.bind``, the Engine's phase order, then
``recover_cluster_sandboxes``), so the real d153 clients run against E2B
with no cluster job and no launch guard.

Its policy is the committed reference policy with the host switched to
``backend = "e2b"`` (``RIG_DIFFERENCES`` lists every change): there is no
committed E2B policy yet (the owner's sizing decision comes first), so the
rig keeps the d153 shapes, networks, output and byte limits and changes only
where the sandboxes are. The key is read by the harness from the variable
``--key-env`` names (default ``E2B_API_KEY``, the policy's ``api_key_env``)
or from ``--key-file``; it is never printed or written. Every sandbox the
broker makes carries the harness's ``rsi_run_id`` metadata (run ids start
with ``d153-``, which ``setup/e2b_team.py`` counts as d153's) and E2B's
``on_timeout = kill`` lifecycle with its env's lifetime (at most
``--lifetime-sec``), so one the rig leaves is killed by E2B. The bundled
E2B client keeps no run sandbox ledger (it lists by metadata), so the
cleanup proof is the recovery's listing.

The E2B team is shared with other work: the rig's live caps are small
(``--live``, default 2 per phase) and it never lists or touches a sandbox
without its run's metadata.

  python setup/e2b_rig.py serve --run-root DIR [--run-id ID] [--phase work|judge] [--live 2] [--lifetime-sec 1800]

Run it with a Python that imports the bundled harness and its ``e2b`` extra.
"""

from __future__ import annotations

import argparse
import os
import secrets
import sys
import time
import tomllib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import daytona_rig  # noqa: E402
from daytona_rig import RigError, dump_toml  # noqa: E402

TASK_ROOT = Path(__file__).resolve().parents[1]
POLICY = TASK_ROOT / "operator-policy.daytona.toml"
KEY_ENV = "E2B_API_KEY"
SHAPE = daytona_rig.SHAPE
RIG_DIFFERENCES = [
    *daytona_rig.RIG_DIFFERENCES,
    "Backend e2b: the committed reference policy's [environments.host] backend becomes \"e2b\" with "
    "[environments.host.e2b] (the key's variable or file, template_prefix d153, max_sandbox_hours 1) in place "
    "of [environments.host.daytona]; there is no committed E2B policy yet.",
    "E2B sizes a template by its cpus and memory only (template_shape); the policy's 10240 MiB disk is not "
    "applied, the sandbox gets the team tier's disk.",
    "The endpoint's socket directory is under the host's TMPDIR, not /tmp.",
]


def policy_text(*, key_env: str | None = KEY_ENV, key_file: str | None = None, live: int = 2,
                lifetime_sec: int = 1800, prefix: str = "d153", base: Path = POLICY) -> str:
    """The committed reference policy at the rig's caps, on E2B (see the module)."""
    if (key_env is None) == (key_file is None):
        raise RigError("give exactly one of key_env and key_file")
    if lifetime_sec > 3600:
        raise RigError("--lifetime-sec must fit the rig's max_sandbox_hours of 1 (3600 s)")
    text = daytona_rig.policy_text("/placeholder", live=live, lifetime_sec=lifetime_sec, prefix=prefix, base=base)
    policy = tomllib.loads(text)
    host = policy["environments"]["host"]
    host.pop("daytona", None)
    host["backend"] = "e2b"
    e2b: dict = {"template_prefix": prefix, "max_sandbox_hours": 1}
    if key_file is not None:
        e2b["api_key_file"] = str(key_file)
    else:
        e2b["api_key_env"] = key_env
    host["e2b"] = e2b
    return dump_toml(policy)


class Rig(daytona_rig.Rig):
    """One run of the bundled broker over E2B (see the module); the Daytona rig with an E2B policy."""

    scratch_parent = None  # the host's TMPDIR
    differences = RIG_DIFFERENCES

    def __init__(self, run_root: Path, *, key_env: str | None = KEY_ENV, **kwargs) -> None:
        key_file = kwargs.pop("key_file", None)
        self.key_env = None if key_file else key_env
        kwargs.setdefault("run_id", new_run_id())
        super().__init__(run_root, key_file=key_file or "-", **kwargs)
        self.key_file = key_file

    def check_key(self) -> None:
        if self.key_env and not os.environ.get(self.key_env, "").strip():
            raise RigError(f"no E2B key: set {self.key_env}")

    def policy(self) -> str:
        return policy_text(key_env=self.key_env, key_file=self.key_file, live=self.live,
                           lifetime_sec=self.lifetime_sec)


def new_run_id() -> str:
    return "d153-e2b-rig-" + time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) + "-" + secrets.token_hex(3)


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
    run.add_argument("--key-env", default=KEY_ENV)
    run.add_argument("--key-file")
    args = parser.parse_args(argv)
    try:
        rig = Rig(args.run_root, key_env=args.key_env, key_file=args.key_file, run_id=args.run_id,
                  phase=args.phase, round_id=args.round, live=args.live, lifetime_sec=args.lifetime_sec,
                  deadline_sec=args.deadline_sec)
        return daytona_rig.serve_rig(rig, args.deadline_sec)
    except RigError as error:
        print(f"e2b_rig: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
