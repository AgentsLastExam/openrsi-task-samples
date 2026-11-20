#!/usr/bin/env python3
"""Find, count and end the leftover Daytona sandboxes of d153 (decision 2 of
V3_PLAN.md; it replaces the E2B reaper of work package 16 and the E2B live
count of the launch kit's submit step).

The organization's key of 2026-10-30 could neither list nor delete
sandboxes (VERIFIED 2026-10-30: a listing returned no items, a delete was
refused with 403, a get by id worked, and a stop removed an ephemeral
sandbox); its replacement of 2026-11-04 lists and deletes (MEASURED
2026-11-04). Since a later rotation could drop either again, this tool
finds sandboxes through four sources, each candidate confirmed with a get:

* the ledger of the operator tools (``daytona_ledger``; prewarm sandboxes
  and anything else these tools created on this host);
* the harness leases given with ``--lease`` (``<run dir>/leases/<run id>.json``):
  every env's service ``sandbox_id``, and, for an env the lease shows
  without one (a create in flight), the broker's sandbox name
  ``<template_prefix>-<env id>``;
* the harness's run sandbox ledger (``<run_id>.sandboxes.jsonl`` beside
  each given lease, and every ``<run_root>/*/leases/*.sandboxes.jsonl``
  under ``--run-root``), read only through the bundled harness's own
  ``SandboxLedger`` (recovery owns that file; this tool never writes it):
  every open entry, by its sandbox id, else by its name. It also names the
  broker's template build sandboxes, which carry no Daytona labels and no
  lease names. An entry without an id whose name finds nothing is
  ``unconfirmed`` while it is younger than the harness's ``PENDING_SEC``
  (360 s: its create may still be on its way), and is ignored after that,
  as the harness itself ends it;
* the listing by label, when the key can list.

Two modes:

* ``count`` (the launch precheck): the sandboxes of every source that still
  exist, by run and phase (by the ledger's metadata for an unlabelled one:
  ``<run>/template-build``), and the candidates that could not be read
  (``unconfirmed``). With a key that can list, the listing covers the whole
  organization, and every sandbox it shows that no d153 label (``rsi_run_id``
  or ``d153_tool``) and no d153 source names is ``foreign``. The precheck
  requires ``live_sandboxes`` 0 (d153 and foreign alike) and no unconfirmed
  candidate. With a key that cannot list it cannot see sandboxes another
  host or another user of the organization made, which is why a d153 run
  keeps the organization to itself (V3_PLAN.md, "Sandboxes on Daytona").
* ``reap --run-id RUN`` (after any abnormal end: wait until the job is gone,
  then this, or ``rsi-harness recover --cluster``): ends every sandbox
  whose labels carry ``rsi_run_id`` RUN (optionally one phase or round),
  and every unlabelled template build sandbox of RUN that the run's sandbox
  ledger names (ledger metadata ``rsi_run_id`` RUN and ``rsi_role``
  ``template-build``, its name the entry's and starting with
  ``<template_prefix>-``), with the cleanup of ``daytona_ops``, records each
  outcome in the tools' ledger, and exits 0 only when none of them is left.
  A candidate that matches neither way is never touched.

The key is read only from the file named by ``D153_DAYTONA_KEY_FILE`` (or
``--key-file``); it is never printed. Run it with the harness venv (the
``daytona`` extra).

  python setup/daytona_reap.py count [--lease FILE ...] [--run-root DIR] [--report FILE]
  python setup/daytona_reap.py reap --run-id RUN [--phase judge] [--round-id R] [--lease FILE ...] [--run-root DIR]
                                    [--dry-run]
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from collections.abc import Callable
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import daytona_ops  # noqa: E402
from daytona_ledger import CLOSED_OUTCOMES, GONE, Ledger, past_ttl, pending_expired  # noqa: E402

META = "rsi_"
RUN_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@+-]{0,255}$")
DEFAULT_PREFIX = "d153"
D153_LABELS = (META + "run_id", "d153_tool")
TEMPLATE_BUILD = "template-build"
# The bundled harness's PENDING_SEC (sandbox_daytona.py: 2 * CREATE_SEC): a
# ledger entry without an id younger than this may still be landing.
HARNESS_PENDING_S = 360.0
HARNESS_SRC = daytona_ops.REPO_ROOT / "RSI-Harness" / "src"
LEDGER_SUFFIX = ".sandboxes.jsonl"


class ReapError(RuntimeError):
    pass


def selector(run_id: str, phase: str | None = None, round_id: str | None = None) -> dict[str, str]:
    if not RUN_ID.match(run_id or ""):
        raise ReapError(f"refusing run id {run_id!r}")
    chosen = {META + "run_id": run_id}
    if phase:
        chosen[META + "phase"] = phase
    if round_id:
        chosen[META + "round_id"] = round_id
    return chosen


def matches(labels: dict, chosen: dict[str, str]) -> bool:
    return all((labels or {}).get(key) == value for key, value in chosen.items())


def lease_candidates(path: Path, prefix: str = DEFAULT_PREFIX) -> list[dict]:
    """Sandbox ids (and names of creates in flight) of a harness lease's
    Daytona envs (lease schema 7: ``sandbox_envs[].services[].sandbox_id``)."""
    lease = json.loads(Path(path).read_text())
    if lease.get("schema_version") != 7:
        raise ReapError(f"{path}: lease schema {lease.get('schema_version')}, expected 7")
    daytona = lease.get("sandbox_daytona") or {}
    prefix = daytona.get("template_prefix") or prefix
    out = []
    for env in lease.get("sandbox_envs") or ():
        if env.get("backend") != "daytona" or env.get("state") == "removed":
            continue
        ids = [s.get("sandbox_id") for s in env.get("services") or () if s.get("sandbox_id")
               and s.get("state") != "removed"]
        if ids:
            out += [{"id": sid, "source": "lease", "run": lease.get("run_id")} for sid in ids]
        else:
            out.append({"name": f"{prefix}-{env['env_id']}", "source": "lease", "run": lease.get("run_id")})
    return out


def _harness_ledger_module():
    """The bundled harness's ``sandbox_remote_ledger`` (standard library
    only), imported from ``RSI-Harness/src`` unless a harness is loaded."""
    if "rsi_harness" not in sys.modules and str(HARNESS_SRC) not in sys.path:
        sys.path.insert(0, str(HARNESS_SRC))
    from rsi_harness.runtime import sandbox_remote_ledger
    return sandbox_remote_ledger


def harness_ledgers(leases: list[Path], run_roots: list[Path]) -> list[tuple[Path, str, str | None]]:
    """(ledger file, run id, template prefix or None) of the harness's run
    sandbox ledgers beside the given leases and under the run roots, each
    once; the prefix is the lease's ``sandbox_daytona.template_prefix``."""
    module = _harness_ledger_module()
    found: dict[Path, tuple[Path, str, str | None]] = {}

    def prefix_of(lease_path: Path) -> str | None:
        try:
            lease = json.loads(lease_path.read_text())
        except (OSError, ValueError):
            return None
        return ((lease.get("sandbox_daytona") or {}).get("template_prefix")) if isinstance(lease, dict) else None

    for path in leases:
        lease = json.loads(Path(path).read_text())
        run_id = str(lease.get("run_id") or Path(path).stem)
        ledger = module.sandbox_ledger_path(Path(path).parent, run_id)
        found.setdefault(ledger.absolute(), (ledger, run_id, prefix_of(Path(path))))
    for root in run_roots:
        if not Path(root).is_dir():
            raise ReapError(f"{root}: no run root directory")
        for ledger in sorted(Path(root).glob(f"*/leases/*{LEDGER_SUFFIX}")):
            run_id = ledger.name[: -len(LEDGER_SUFFIX)]
            found.setdefault(ledger.absolute(), (ledger, run_id, prefix_of(ledger.with_name(f"{run_id}.json"))))
    return list(found.values())


def harness_candidates(ledgers: list[tuple[Path, str, str | None]], *, now: float | None = None) -> list[dict]:
    """The open entries of the harness's run sandbox ledgers, read only."""
    module = _harness_ledger_module()
    now = time.time() if now is None else now
    out = []
    for path, run_id, prefix in ledgers:
        if not path.exists():
            continue
        for entry in module.SandboxLedger(path, run_id).open_entries():
            out.append({"id": entry.sandbox_id, "name": entry.name, "source": "harness_ledger",
                        "run": entry.metadata.get(META + "run_id", run_id), "metadata": dict(entry.metadata),
                        "prefix": prefix, "age_s": round(now - entry.created_at, 1), "ledger": str(path)})
    return out


def discover(client, ledger: Ledger | None, leases: list[Path], *, labels: dict[str, str] | None = None,
             prefix: str = DEFAULT_PREFIX, run_roots: list[Path] = (), now: float | None = None,
             ) -> tuple[list[daytona_ops.Box], list[dict], list[dict], dict[str, dict]]:
    """(existing sandboxes, candidates that could not be read, ledger entries
    found gone, the d153 source of each sandbox a d153 source named), each
    sandbox once. A tools' ledger entry is closed as gone only when this pass
    read another sandbox (so the key sees the organization) or the entry is
    past its TTL; a create without an id only after its grace. A harness
    ledger entry is never written here: one whose id finds nothing is gone
    (the harness ends it alike), one without an id whose name finds nothing
    is unconfirmed until it is ``HARNESS_PENDING_S`` old."""
    candidates: list[dict] = []
    if ledger is not None:
        for entry in ledger.open_entries():
            candidates.append({"id": entry.get("sandbox_id"), "name": entry.get("name"), "source": "ledger",
                               "entry": entry})
    for path in leases:
        candidates += lease_candidates(path, prefix)
    candidates += harness_candidates(harness_ledgers(list(leases), list(run_roots)), now=now)
    found: dict[str, daytona_ops.Box] = {}
    named: dict[str, dict] = {}
    unreadable: list[dict] = []
    missing: list[dict] = []
    for box in client.list(labels or {}):
        if box.state not in daytona_ops.GONE_STATES:
            found[box.id] = box
    for cand in candidates:
        key = cand.get("id") or cand.get("name")
        if not key:
            continue
        try:
            box = client.get(key)
        except daytona_ops.OpsError as error:
            unreadable.append({k: v for k, v in cand.items() if k != "entry"} | {"error": str(error)[:200]})
            continue
        if box is None or box.state in daytona_ops.GONE_STATES:
            if cand["source"] == "harness_ledger" and not cand.get("id") and cand["age_s"] < HARNESS_PENDING_S:
                unreadable.append({k: v for k, v in cand.items() if k != "metadata"}
                                  | {"error": "create may be in flight"})
            elif cand["source"] != "harness_ledger":
                missing.append(cand)
            continue
        found.setdefault(box.id, box)
        source = named.setdefault(box.id, {"sources": []})
        if cand["source"] not in source["sources"]:
            source["sources"].append(cand["source"])
        if cand["source"] == "harness_ledger":
            source.update(metadata=cand["metadata"], name=cand["name"], prefix=cand["prefix"])
    gone: list[dict] = []
    for cand in missing:
        entry = cand.get("entry")
        if entry is None:
            continue
        sees_org = bool(found) or past_ttl(entry)
        if entry.get("sandbox_id") is None and not pending_expired(entry):
            unreadable.append({"name": entry.get("name"), "source": "ledger", "error": "create may be in flight"})
            continue
        if sees_org:
            gone.append(entry)
        else:
            unreadable.append({"id": entry.get("sandbox_id"), "name": entry.get("name"), "source": "ledger",
                               "error": "not found, and nothing read this pass proves the key sees the organization"})
    return list(found.values()), unreadable, gone, named


def is_d153(box: daytona_ops.Box, named: dict[str, dict]) -> bool:
    return box.id in named or any(box.labels.get(label) for label in D153_LABELS)


def group(box: daytona_ops.Box, named: dict[str, dict]) -> str:
    """``<run or tool>/<phase>``, from the labels, else the ledger's metadata."""
    labels = box.labels
    if any(labels.get(label) for label in D153_LABELS):
        return f"{labels.get(META + 'run_id', labels.get('d153_tool', '?'))}/{labels.get(META + 'phase', '-')}"
    meta = (named.get(box.id) or {}).get("metadata") or {}
    if meta:
        return f"{meta.get(META + 'run_id', '?')}/{meta.get(META + 'phase') or meta.get(META + 'role') or '-'}"
    return "?/-"


def ledger_build_match(box: daytona_ops.Box, named: dict[str, dict], chosen: dict[str, str],
                       prefix: str) -> bool:
    """An unlabelled template build sandbox of the chosen run: the run's
    sandbox ledger names it with metadata holding the selector and the role
    ``template-build``, under its own name, which carries the template
    prefix."""
    source = named.get(box.id) or {}
    meta = source.get("metadata") or {}
    want = source.get("prefix") or prefix
    return (meta.get(META + "role") == TEMPLATE_BUILD and chosen.items() <= meta.items()
            and bool(box.name) and box.name == source.get("name") and box.name.startswith(f"{want}-"))


def close_gone(ledger: Ledger | None, gone: list[dict]) -> None:
    if ledger is None:
        return
    for entry in gone:
        ledger.record_end(entry.get("sandbox_id"), GONE, name=entry.get("name"), detail="not found on a later read")


def count(client, ledger: Ledger | None, leases: list[Path], *, prefix: str = DEFAULT_PREFIX,
          run_roots: list[Path] = (), now: float | None = None) -> dict:
    boxes, unreadable, gone, named = discover(client, ledger, leases, prefix=prefix, run_roots=run_roots, now=now)
    close_gone(ledger, gone)
    ours = [b for b in boxes if is_d153(b, named)]
    foreign = [b for b in boxes if not is_d153(b, named)]
    by: dict[str, int] = {}
    for box in ours:
        key = group(box, named)
        by[key] = by.get(key, 0) + 1
    return {"live_sandboxes": len(boxes), "d153_sandboxes": len(ours), "foreign_sandboxes": len(foreign),
            "by_run_and_phase": dict(sorted(by.items())),
            "live": [{"id": b.id, "name": b.name, "state": b.state, "group": group(b, named),
                      "sources": (named.get(b.id) or {}).get("sources", ["listing"])} for b in ours],
            "foreign": [{"id": b.id, "name": b.name, "state": b.state} for b in foreign],
            "unconfirmed": unreadable, "ok": not boxes and not unreadable}


def reap(client, ledger: Ledger | None, leases: list[Path], chosen: dict[str, str], *, dry_run: bool = False,
         prefix: str = DEFAULT_PREFIX, sleep: Callable[[float], None] = time.sleep,
         out: Callable[[str], None] = print, run_roots: list[Path] = (), now: float | None = None) -> dict:
    boxes, unreadable, gone, named = discover(client, ledger, leases, labels=chosen, prefix=prefix,
                                              run_roots=run_roots, now=now)
    close_gone(ledger, gone)
    matched = [b for b in boxes if matches(b.labels, chosen) or ledger_build_match(b, named, chosen, prefix)]
    report = {"selector": chosen, "dry_run": dry_run,
              "matched": [{"id": b.id, "name": b.name, "state": b.state} for b in matched],
              "ignored_not_matching": len(boxes) - len(matched), "unconfirmed": unreadable, "ended": {},
              "left": []}
    if dry_run:
        report["left"] = [b.id for b in matched]
        report["ok"] = True
        return report
    for box in matched:
        outcome = daytona_ops.cleanup(client, box, ledger, sleep=sleep)
        report["ended"][box.id] = outcome
        out(f"{outcome} {box.id}")
        if outcome not in CLOSED_OUTCOMES:
            report["left"].append(box.id)
    report["ok"] = not report["left"] and not unreadable
    return report


def main(argv: list[str] | None = None, client=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("mode", choices=("count", "reap"))
    parser.add_argument("--run-id")
    parser.add_argument("--phase", help="reap: only sandboxes of this phase (judge or work)")
    parser.add_argument("--round-id", help="reap: only sandboxes of this round")
    parser.add_argument("--lease", type=Path, action="append", default=[], help="a harness lease file; repeatable")
    parser.add_argument("--run-root", type=Path, action="append", default=[],
                        help="a run root: every <run_root>/*/leases/*.sandboxes.jsonl; repeatable")
    parser.add_argument("--prefix", default=DEFAULT_PREFIX, help="the policy's template_prefix")
    parser.add_argument("--dry-run", action="store_true", help="reap: list only")
    parser.add_argument("--ledger", type=Path)
    parser.add_argument("--report", type=Path)
    parser.add_argument("--key-file")
    parser.add_argument("--target", default=daytona_ops.DEFAULT_TARGET)
    parser.add_argument("--api-url")
    args = parser.parse_args(argv)
    try:
        ledger = Ledger(args.ledger) if args.ledger else Ledger.from_env()
        if args.mode == "reap":
            chosen = selector(args.run_id or "", args.phase, args.round_id)
        if client is None:
            client = daytona_ops.real_ops(args.key_file, args.target, args.api_url)
        if args.mode == "count":
            report = count(client, ledger, args.lease, prefix=args.prefix, run_roots=args.run_root)
        else:
            report = reap(client, ledger, args.lease, chosen, dry_run=args.dry_run, prefix=args.prefix,
                          run_roots=args.run_root)
    except (ReapError, daytona_ops.OpsError, OSError, ValueError) as error:
        print(f"daytona_reap: {error}", file=sys.stderr)
        return 2
    if args.report:
        args.report.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
    if args.mode == "count":
        print(json.dumps({"live_sandboxes": report["live_sandboxes"], "d153_sandboxes": report["d153_sandboxes"],
                          "foreign_sandboxes": report["foreign_sandboxes"],
                          "by_run_and_phase": report["by_run_and_phase"],
                          "unconfirmed": len(report["unconfirmed"]), "ok": report["ok"]}, sort_keys=True))
    else:
        print(json.dumps({"selector": report["selector"], "dry_run": report["dry_run"],
                          "matched": len(report["matched"]), "left": report["left"],
                          "unconfirmed": len(report["unconfirmed"]), "ok": report["ok"]}, sort_keys=True))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
