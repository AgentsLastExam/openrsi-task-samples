#!/usr/bin/env python3
"""The E2B team's load, d153's share of it and d153's sizing against the
team's sandbox limit (WP-v3-7 of V3_PLAN.md after the owner's decision of
2026-11-06 to move every sandbox from Daytona back to E2B).

The E2B team is shared with other work, so unlike the Daytona organization
it is never idle: every count splits the team's sandboxes into d153's own
and foreign ones, and only d153's are ever acted on. A sandbox is d153's
when its metadata carries a ``d153_`` key (the operator tools' and the live
checks' tags, ``d153_tool``, ``d153_check``, ``d153_agent``), an
``rsi_run_id`` given with ``--run-id`` or starting with ``d153-`` (the rigs'
runs), or an ``rsi_task_id`` naming the task. A template is d153's when one
of its names or aliases starts with the template prefix (``d153-``).

Modes, all read only except ``reap``:

* ``load``: every running and paused sandbox of the team (the REST listing
  ``GET /v2/sandboxes``, paged), totals of sandboxes, vCPU, memory and disk
  by state, d153's apart, the largest foreign groups by metadata key, and
  the team's template count (``GET /templates``) with d153's. Nothing in
  the report names a key or another user's metadata values beyond the
  group key's name.
* ``count``: d153's live sandboxes (running and paused); the launch
  precheck and ``reap_count_zero`` need 0. Foreign sandboxes are reported,
  never a refusal (the team is shared).
* ``size``: d153's peak against the team's sandbox limit given the load
  (``--load`` a report of ``load``): the peak is Work's committed cap plus
  the Judge's 84, the probes' 4 and the environment route's 16
  (``daytona_quota.needed`` with the route in the same team, decision 2 of
  2026-11-06), all counted as running (conservative: E2B pauses Work's
  sandboxes during a Judge round, and whether a paused sandbox counts
  against the team's concurrency limit is not measured). It fits when the
  foreign running load plus the peak is at most the limit.
* ``reap --agent NAME`` or ``--run-id RUN``: kills only d153's sandboxes
  whose ``d153_agent`` is NAME or whose ``rsi_run_id`` is RUN, then lists
  again until none is left (bounded); never another sandbox, never a
  template.

The key is read from ``--key-env`` (default ``E2B_API_KEY``) or
``--key-file``; it is sent only in the ``X-API-Key`` header and never
printed. Standard library only.

  python setup/e2b_team.py load [--report FILE]
  python setup/e2b_team.py count [--run-id RUN ...] [--report FILE]
  python setup/e2b_team.py size --load FILE [--limit 500] [--report FILE]
  python setup/e2b_team.py reap (--agent NAME | --run-id RUN) [--report FILE]

Exit status: 0 done (``count``: none live; ``size``: it fits; ``reap``:
none left); 1 not; 2 bad input or an API error.
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

import daytona_quota  # noqa: E402

TASK_ROOT = Path(__file__).resolve().parents[1]
API = "https://api.e2b.app"
TEAM_LIMIT = 500  # the owner's statement of 2026-11-06 (issue 17, decision 1); not readable with an API key
TASK_NAME = "nemotron-lightning-swe-sft-frontier"
TEMPLATE_PREFIX = "d153-"
PAGE = 100
STATES = ("running", "paused")


class TeamError(RuntimeError):
    pass


def stamp() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def read_key(key_env: str | None = "E2B_API_KEY", key_file: str | None = None) -> str:
    if key_file:
        try:
            text = Path(key_file).read_text()
        except OSError as error:
            raise TeamError(f"key file {key_file} unreadable ({type(error).__name__})") from None
        where = f"key file {key_file}"
    else:
        text, where = os.environ.get(key_env or "", ""), f"variable {key_env}"
    key = text.strip()
    if not key or any(c.isspace() for c in key):
        raise TeamError(f"{where} holds no key")
    return key


class Api:
    """The few REST calls this tool makes (``get`` and ``delete``), with the key in one header only."""

    def __init__(self, key: str, base: str = API, timeout: float = 60.0) -> None:
        self._key, self.base, self.timeout = key, base.rstrip("/"), timeout

    def request(self, method: str, path: str, query: Iterable[tuple[str, str]] = ()) -> tuple[int, dict, Any]:
        url = self.base + path + ("?" + urllib.parse.urlencode(list(query)) if query else "")
        req = urllib.request.Request(url, method=method, headers={"X-API-Key": self._key,
                                                                  "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as response:
                status, headers, body = response.status, dict(response.headers), response.read()
        except urllib.error.HTTPError as error:
            status, headers, body = error.code, dict(error.headers or {}), error.read()
        except (urllib.error.URLError, TimeoutError, OSError) as error:
            raise TeamError(f"{method} {path}: {type(error).__name__}") from None
        try:
            data = json.loads(body) if body else None
        except ValueError:
            data = None
        return status, {k.lower(): v for k, v in headers.items()}, data


def list_sandboxes(api, states: Iterable[str] = STATES, metadata: Mapping[str, str] | None = None) -> list[dict]:
    """Every sandbox of the team in ``states`` (paged by ``nextToken``)."""
    found: list[dict] = []
    token = None
    for _ in range(10000):
        query = [("state", ",".join(states)), ("limit", str(PAGE))]
        if metadata:
            query.append(("metadata", urllib.parse.urlencode(sorted(metadata.items()))))
        if token:
            query.append(("nextToken", token))
        status, headers, data = api.request("GET", "/v2/sandboxes", query)
        if status != 200 or not isinstance(data, list):
            raise TeamError(f"GET /v2/sandboxes: {status}")
        found.extend(item for item in data if isinstance(item, dict))
        token = headers.get("x-next-token")
        if not token or not data:
            break
    else:
        raise TeamError("GET /v2/sandboxes: paging did not end")
    unique = {item.get("sandboxID"): item for item in found}
    return list(unique.values())


def list_templates(api) -> list[dict]:
    """Every template of the team (``GET /v2/templates``, paged by ``nextToken``).

    The old ``GET /templates`` answers 400 once a team holds more than 5000 templates (measured 2026-11-09:
    "update to the latest E2B SDK or list them with GET /v2/templates")."""
    found: list[dict] = []
    token = None
    for _ in range(10000):
        query = [("limit", str(PAGE))] + ([("nextToken", token)] if token else [])
        status, headers, data = api.request("GET", "/v2/templates", query)
        if status != 200 or not isinstance(data, list):
            raise TeamError(f"GET /v2/templates: {status}")
        found.extend(item for item in data if isinstance(item, dict))
        token = headers.get("x-next-token")
        if not token or not data:
            break
    else:
        raise TeamError("GET /v2/templates: paging did not end")
    unique = {item.get("templateID") or id(item): item for item in found}
    return list(unique.values())


def is_d153(metadata: Mapping[str, Any] | None, run_ids: Iterable[str] = ()) -> bool:
    metadata = metadata or {}
    if any(str(k).startswith("d153_") for k in metadata):
        return True
    run = str(metadata.get("rsi_run_id") or "")
    if run and (run in set(run_ids) or run.startswith("d153-")):
        return True
    return TASK_NAME in str(metadata.get("rsi_task_id") or "")


def is_d153_template(template: Mapping[str, Any], prefix: str = TEMPLATE_PREFIX) -> bool:
    names = list(template.get("aliases") or []) + [str(n).rpartition("/")[2] for n in template.get("names") or []]
    return any(str(n).startswith(prefix) for n in names)


def totals(boxes: Iterable[Mapping[str, Any]]) -> dict:
    boxes = list(boxes)
    return {"sandboxes": len(boxes), "vcpu": sum(int(b.get("cpuCount") or 0) for b in boxes),
            "memory_gib": round(sum(int(b.get("memoryMB") or 0) for b in boxes) / 1024, 1),
            "disk_gib": round(sum(int(b.get("diskSizeMB") or 0) for b in boxes) / 1024, 1)}


def group_key(metadata: Mapping[str, Any] | None) -> str:
    """A foreign sandbox's group: its metadata key names, never their values."""
    return ",".join(sorted(map(str, metadata or {}))) or "(no metadata)"


def summarize(boxes: list[dict], templates: list[dict] | None, run_ids: Iterable[str] = ()) -> dict:
    run_ids = list(run_ids)
    ours = [b for b in boxes if is_d153(b.get("metadata"), run_ids)]
    foreign = [b for b in boxes if not is_d153(b.get("metadata"), run_ids)]
    report: dict[str, Any] = {
        "team": {state: totals(b for b in boxes if b.get("state") == state) for state in STATES},
        "d153": {state: totals(b for b in ours if b.get("state") == state) for state in STATES},
        "foreign": {state: totals(b for b in foreign if b.get("state") == state) for state in STATES},
        "d153_sandboxes": sorted(({"id": b.get("sandboxID"), "state": b.get("state"),
                                   "metadata": b.get("metadata") or {}} for b in ours), key=lambda x: str(x["id"])),
        "foreign_groups": dict(Counter(group_key(b.get("metadata")) for b in foreign).most_common(8)),
        "foreign_shapes": {f"{k[0]} vCPU {k[1]} MiB": n for k, n in Counter(
            (b.get("cpuCount"), b.get("memoryMB")) for b in foreign).most_common(8)},
    }
    if templates is not None:
        ours_t = [t for t in templates if is_d153_template(t)]
        report["templates"] = {"team": len(templates), "d153": len(ours_t),
                               "d153_names": sorted({str(a) for t in ours_t for a in t.get("aliases") or []})[:50],
                               "building_or_failed": sum(t.get("buildStatus") not in (None, "ready")
                                                         for t in templates)}
    return report


def size(foreign_running: int, *, limit: int = TEAM_LIMIT, work: int, judge: int = daytona_quota.JUDGE,
         probes: int = daytona_quota.PROBES, route: int = daytona_quota.ROUTE) -> dict:
    """d153's peak (Work, the Judge, the probes and the route, all running) against what the team leaves."""
    if limit <= 0 or foreign_running < 0 or work < 0:
        raise ValueError("limit, load and work must be positive")
    need = daytona_quota.needed(work, route_in_org=True, judge=judge, probes=probes, route=route)
    headroom = limit - foreign_running
    others = judge + probes + route
    report = {"team_limit": limit, "foreign_running": foreign_running, "headroom": headroom,
              "work_committed": work, "judge": judge, "probes": probes, "route": route,
              "peak_sandboxes": need["sandboxes"], "needed": need,
              "fits": need["sandboxes"] <= headroom, "work_max": max(headroom - others, 0),
              "others_fit": others <= headroom, "work_floor": daytona_quota.WORK_FLOOR,
              "fits_floor": headroom - others >= daytona_quota.WORK_FLOOR,
              "short_by": max(need["sandboxes"] - headroom, 0),
              "foreign_running_max_for_peak": limit - need["sandboxes"]}
    report["ok"] = report["fits"]
    return report


def reap(api, *, agent: str | None = None, run_id: str | None = None, bound: float = 120.0,
         sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic) -> dict:
    """Kill d153's sandboxes of one agent tag or one run (see the module); never another."""
    if bool(agent) == bool(run_id):
        raise TeamError("reap needs exactly one of --agent and --run-id")
    selector = {"d153_agent": agent} if agent else {"rsi_run_id": run_id}

    def mine() -> list[dict]:
        return [b for b in list_sandboxes(api, metadata=selector)
                if is_d153(b.get("metadata"), [run_id] if run_id else [])
                and all((b.get("metadata") or {}).get(k) == v for k, v in selector.items())]

    killed: dict[str, int] = {}
    for box in mine():
        status, _, _ = api.request("DELETE", f"/sandboxes/{urllib.parse.quote(str(box['sandboxID']))}")
        killed[str(box["sandboxID"])] = status
    began, left = clock(), mine()
    while left and clock() - began < bound:
        sleep(2.0)
        left = mine()
    return {"selector": selector, "killed": killed, "left": [b.get("sandboxID") for b in left], "ok": not left}


def committed_work() -> int:
    policy = TASK_ROOT / "operator-policy.daytona.toml"
    return daytona_quota.committed_work(policy, TASK_ROOT / "task.toml")


def write(report: dict, path: Path | None) -> None:
    if path is not None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(report, indent=1, sort_keys=True) + "\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("mode", choices=("load", "count", "size", "reap"))
    parser.add_argument("--key-env", default="E2B_API_KEY")
    parser.add_argument("--key-file")
    parser.add_argument("--api", default=API)
    parser.add_argument("--run-id", action="append", default=[])
    parser.add_argument("--agent")
    parser.add_argument("--load", type=Path, help="size: a report of load")
    parser.add_argument("--limit", type=int, default=TEAM_LIMIT)
    parser.add_argument("--work", type=int, help="size: what if for Work's cap (default the committed one)")
    parser.add_argument("--report", type=Path)
    args = parser.parse_args(argv)
    try:
        base = {"mode": args.mode, "measured_utc": stamp(), "host": socket.gethostname().split(".")[0]}
        if args.mode == "size":
            if args.load is None:
                raise TeamError("size needs --load FILE (a report of load)")
            load = json.loads(args.load.read_text())
            work = committed_work() if args.work is None else args.work
            report = {**base, **size(int(load["foreign"]["running"]["sandboxes"]), limit=args.limit, work=work),
                      "load_measured_utc": load.get("measured_utc")}
        else:
            api = Api(read_key(args.key_env, args.key_file), args.api)
            if args.mode == "load":
                report = {**base, **summarize(list_sandboxes(api), list_templates(api), args.run_id), "ok": True}
            elif args.mode == "count":
                summary = summarize(list_sandboxes(api), None, args.run_id)
                live = summary["d153"]["running"]["sandboxes"] + summary["d153"]["paused"]["sandboxes"]
                report = {**base, "live_sandboxes": live, "d153_sandboxes": summary["d153_sandboxes"],
                          "foreign": summary["foreign"], "ok": live == 0}
            else:
                report = {**base, **reap(api, agent=args.agent, run_id=args.run_id[0] if args.run_id else None)}
    except (TeamError, ValueError, KeyError, OSError) as error:
        print(f"e2b_team: {error}", file=sys.stderr)
        return 2
    write(report, args.report)
    print(json.dumps({k: report.get(k) for k in ("mode", "ok", "live_sandboxes", "fits", "short_by", "team")
                      if k in report}, sort_keys=True), flush=True)
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
