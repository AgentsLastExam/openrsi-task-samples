#!/usr/bin/env python3
"""Size the d153 sandbox grant against the Daytona organization's quota
(decisions 2 and 7 of V3_PLAN.md; WP-v3-7).

On Daytona a frozen sandbox stays started (the bundled harness freezes
Daytona sandboxes with signals, ``freeze = "signal"`` in
``sandbox_daytona.py``; Daytona's container sandboxes cannot pause), so
during a Judge round Work's sandboxes still count against the quota, and
keep billing, beside the round's. The live peak is therefore

    S = W + J + P (+ R when the environment route shares the organization)

sandboxes of 4 vCPU, 8 GiB and 10 GiB each (the organization's per sandbox
ceiling, measured 2026-10-30), with W Work's cap, J = 84 the Judge's (C* 75
plus 9), P = 4 for the operator's probes and the broker's template probes,
and R the route's cap (16). The plan puts the route in an organization of
its own, since any key of an organization can exec into any of its
sandboxes; then R does not count here.

Given the quota (vCPU, GiB of memory, optionally GiB of disk and a sandbox
count), ``size`` returns the largest W that fits and the hourly cost of the
peak at the list prices the operator's run kit records (INFERRED: 0.000014
USD per vCPU second and 0.0000045 USD per GiB second of memory; disk not
priced there). ``others_fit`` says whether J + P (+ R) alone fit the quota:
when they do not, the design cannot run at all (no W helps), ``work_max``
is 0 and the report carries no peak and no cost, since that peak cannot
exist. ``needed_for_floor`` is the quota the design needs with Work at its
floor of 16 (104 sandboxes, 416 vCPU, 832 GiB, 1040 GiB with J 84 and P 4).
``--policy`` and ``--task-toml`` check that the committed Work cap fits
that W and that the two agree, and add ``needed_for_committed``.
``--judge N`` is a what if for a smaller Judge cap (a Judge redesign); it is
refused with ``--policy``, whose check is always against the committed J.

  python setup/daytona_quota.py --vcpu N --memory-gib M [--disk-gib D] [--sandboxes S] [--route-in-org]
                                [--judge N] [--policy operator-policy.daytona.toml] [--task-toml task.toml]

Exit status: 0 the committed Work cap fits (or no policy was given and some
W at least the floor fits); 1 it does not fit (the Judge and the probes
alone included); 2 bad input.
"""

from __future__ import annotations

import argparse
import json
import sys
import tomllib
from pathlib import Path

SHAPE = (4, 8, 10)  # vCPU, GiB of memory, GiB of disk per sandbox
JUDGE = 84
PROBES = 4
ROUTE = 16
WORK_FLOOR = 16  # one group of 16 attempts at a time (INFERRED floor)
USD_PER_VCPU_S = 0.000014
USD_PER_GIB_S = 0.0000045


def size(vcpu: int, memory_gib: int, disk_gib: int | None = None, sandboxes: int | None = None, *,
         route_in_org: bool = False, judge: int = JUDGE, probes: int = PROBES, route: int = ROUTE) -> dict:
    if vcpu <= 0 or memory_gib <= 0 or (disk_gib is not None and disk_gib <= 0) or \
            (sandboxes is not None and sandboxes <= 0):
        raise ValueError("quota values must be positive")
    if judge <= 0 or probes < 0:
        raise ValueError("the Judge cap must be positive and the probes at least 0")
    bounds = {"vcpu": vcpu // SHAPE[0], "memory": memory_gib // SHAPE[1]}
    if disk_gib is not None:
        bounds["disk"] = disk_gib // SHAPE[2]
    if sandboxes is not None:
        bounds["sandboxes"] = sandboxes
    peak_cap = min(bounds.values())
    others = judge + probes + (route if route_in_org else 0)
    others_fit = others <= peak_cap
    work = max(peak_cap - others, 0)
    report = {"max_live_sandboxes": peak_cap, "binding": min(bounds, key=bounds.get), "judge": judge,
              "probes": probes, "route_in_org": route if route_in_org else 0, "others": others,
              "others_fit": others_fit, "work_max": work, "work_floor": WORK_FLOOR,
              "fits_floor": others_fit and work >= WORK_FLOOR,
              "needed_for_floor": needed(WORK_FLOOR, route_in_org=route_in_org, judge=judge, probes=probes,
                                         route=route)}
    if others_fit:
        peak = work + others
        report["peak_sandboxes"] = peak
        report["peak_usd_per_hour"] = round(peak * (SHAPE[0] * USD_PER_VCPU_S + SHAPE[1] * USD_PER_GIB_S) * 3600, 2)
    else:
        # No W makes the design fit: the peak (and its cost) cannot exist.
        parts = [f"the Judge ({judge})", f"the probes ({probes})"] + ([f"the route ({route})"] if route_in_org else [])
        report["infeasible"] = (", ".join(parts[:-1]) + " and " + parts[-1]
                                + f" alone need {others} live sandboxes; the quota holds {peak_cap}")
    return report


def needed(work: int, *, route_in_org: bool = False, judge: int = JUDGE, probes: int = PROBES,
           route: int = ROUTE) -> dict:
    """The quota the design needs for a Work cap of ``work``."""
    peak = work + judge + probes + (route if route_in_org else 0)
    return {"sandboxes": peak, "vcpu": peak * SHAPE[0], "memory_gib": peak * SHAPE[1], "disk_gib": peak * SHAPE[2]}


def committed_work(policy: Path, task_toml: Path | None) -> int:
    work = tomllib.loads(policy.read_text())["environments"]["work"]["max_envs_live"]
    if task_toml is not None:
        task = tomllib.loads(task_toml.read_text())
        requested = task["metadata"]["rsi_harness"]["sandbox"]["environments"]["work"]["limits"]["max_envs_live"]
        if requested != work:
            raise ValueError(f"task.toml requests {requested} live Work sandboxes, the policy grants {work}")
    return work


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--vcpu", type=int, required=True)
    parser.add_argument("--memory-gib", type=int, required=True)
    parser.add_argument("--disk-gib", type=int)
    parser.add_argument("--sandboxes", type=int)
    parser.add_argument("--route-in-org", action="store_true")
    parser.add_argument("--judge", type=int, help="what if: another Judge cap (refused with --policy)")
    parser.add_argument("--policy", type=Path)
    parser.add_argument("--task-toml", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.judge is not None and args.policy is not None:
            raise ValueError("--judge is a what if only: the --policy check sizes against the committed "
                             f"Judge cap of {JUDGE}")
        report = size(args.vcpu, args.memory_gib, args.disk_gib, args.sandboxes, route_in_org=args.route_in_org,
                      judge=JUDGE if args.judge is None else args.judge)
        ok = report["fits_floor"]
        if args.policy is not None:
            work = committed_work(args.policy, args.task_toml)
            report["work_committed"] = work
            report["needed_for_committed"] = needed(work, route_in_org=args.route_in_org)
            ok = report["others_fit"] and work <= report["work_max"]
    except (ValueError, KeyError, OSError, tomllib.TOMLDecodeError) as error:
        print(f"daytona_quota: {error}", file=sys.stderr)
        return 2
    report["ok"] = ok
    print(json.dumps(report, sort_keys=True))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
