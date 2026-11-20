"""Command line of the operator monitor (see README.md).

    python setup/monitor status --run-dir DIR [--after N]
    python setup/monitor watch  --run-dir DIR --after N [--dry-run] [--once] [--mode auto|local|remote]
    python setup/monitor stop   --run-dir DIR --after N [--dry-run]          (on the run's node)
    python setup/monitor sample --out FILE [--interval S] [--count N] [--disk PATH ...]
    python setup/monitor report [--config FILE] [--run-dir DIR] [--out DIR] [--period MIN] [--since T] [--until T]
    python setup/monitor live   [--config FILE] --out DIR [--poll S] [--sample] [--duration S]

Every command reads operator records only; ``watch`` and ``stop`` end the
run's Agent as its deadline does, and nothing else writes outside ``--out``.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    __package__ = "monitor"

from monitor import config as config_mod  # noqa: E402
from monitor import sampler as sampler_mod  # noqa: E402
from monitor import timeline, watch  # noqa: E402
from monitor.run import RUN_KINDS, Run, lease_summary  # noqa: E402


def _run(args) -> Run:
    run_dir = Path(args.run_dir)
    if not run_dir.is_dir():
        raise SystemExit(f"monitor: run directory {run_dir} does not exist")
    return Run(run_dir, run_record=args.run_record, logs_leaf=args.logs_leaf)


def _print(value) -> None:
    print(json.dumps(value, sort_keys=True, default=str), flush=True)


def cmd_status(args) -> int:
    run = _run(args)
    out = {"run": run.describe(), "ended": run.ended(), "lease": lease_summary(run.lease()),
           "rounds": run.rounds().summary(), "started_at": run.started_at()}
    if args.after:
        out["decision"] = watch.decide(run, args.after, args.run_kind).as_dict()
    _print(out)
    return 0


def cmd_watch(args) -> int:
    run = _run(args)
    log = None
    if args.log:
        path = Path(args.log)
        path.parent.mkdir(parents=True, exist_ok=True)

        def log(record, _path=path):
            line = json.dumps(record, sort_keys=True, default=str)
            print(line, flush=True)
            with open(_path, "a", encoding="utf-8") as stream:
                stream.write(line + "\n")
    try:
        watcher = watch.Watcher(run, args.after, dry_run=args.dry_run, run_kind=args.run_kind, poll=args.poll,
                                mode=args.mode, log=log, proc_root=args.proc_root, final_wait=args.final_wait,
                                max_attempts=args.max_attempts)
    except watch.WatchError as error:
        print(f"monitor: {error}", file=sys.stderr)
        return watch.EXIT_REFUSED
    return watcher.watch(once=args.once)


def cmd_stop(args) -> int:
    run = _run(args)
    result = watch.stop_agent(run, dry_run=args.dry_run, after=args.after, run_kind=args.run_kind,
                              proc_root=args.proc_root)
    _print(result.as_dict())
    if result.acted or (result.dry_run and result.detail.get("pgrp") and not result.detail.get("error")):
        return watch.EXIT_OK
    if result.detail.get("error") in ("multi_node", "run_kind"):
        return watch.EXIT_REFUSED
    return watch.EXIT_NOT_READY if not result.detail.get("error") else watch.EXIT_FAILED


def cmd_sample(args) -> int:
    reader = None
    if args.run_dir:
        run = _run(args)
        reader = lambda: lease_summary(run.lease())  # noqa: E731
    sampler = sampler_mod.Sampler(args.disk or [], nvidia_smi=args.nvidia_smi, lease_reader=reader)
    written = sampler_mod.loop(sampler, Path(args.out), args.interval, count=args.count, duration=args.duration)
    print(f"monitor: {written} samples appended to {args.out}", file=sys.stderr)
    return 0


def _settings(args, *, live: bool) -> config_mod.Settings:
    return config_mod.load(args.config, run_dir=args.run_dir, run_record=args.run_record, logs_leaf=args.logs_leaf,
                           node_tmp=args.node_tmp, mirror=args.mirror, out=args.out,
                           gateway_config=args.gateway_config, image_gate_config=args.image_gate_config,
                           period_minutes=args.period, utc_offset=args.utc_offset, sources=args.source,
                           only_sources=args.only_sources)


def cmd_report(args) -> int:
    settings = _settings(args, live=False)
    result = timeline.report(settings, since=timeline.parse_when(args.since), until=timeline.parse_when(args.until))
    if settings.out is not None:
        paths = timeline.write_report(result, settings.out)
        print(f"monitor: {result['counts']['events']} events, {result['counts']['alerts']} alerts; "
              f"{paths[0]} and {paths[1]}", file=sys.stderr)
    if args.json:
        print(json.dumps(result, sort_keys=True, default=str))
    elif settings.out is None or args.print:
        sys.stdout.write("".join(d["text"] + "\n" for d in result["digests"]))
    return 0


def cmd_live(args) -> int:
    settings = _settings(args, live=True)
    if settings.out is None:
        print("monitor: live needs --out (or out in the config)", file=sys.stderr)
        return 2
    runner = timeline.Live(settings, poll=args.poll, sample=args.sample)
    for note in settings.notes:
        print(f"monitor: {note}", file=sys.stderr)
    return runner.run(duration=args.duration, polls=args.polls)


def parser() -> argparse.ArgumentParser:
    top = argparse.ArgumentParser(prog="monitor", description=__doc__,
                                  formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = top.add_subparsers(dest="command", required=True)

    def run_args(p, required=True):
        p.add_argument("--run-dir", required=required, help="the harness run directory (RUN_INFO.json, control/, leases/)")
        p.add_argument("--run-record", help="the Judge's operator run record directory (default: the judge_binds "
                                            "source bound at /run/d153-judge)")
        p.add_argument("--logs-leaf", help="the run's log leaf <logs>/runs/<run id>/<task id> (default: RUN_INFO.json)")

    def watch_args(p):
        p.add_argument("--after", type=int, required=True, help="the Nth scored round")
        p.add_argument("--run-kind", choices=RUN_KINDS, help="refuse a run record of another kind")
        p.add_argument("--dry-run", action="store_true", help="decide and find the Agent, send no signal")
        p.add_argument("--proc-root", default="/proc")

    p = sub.add_parser("status", help="the run, its lease, rounds and the watcher's decision")
    run_args(p)
    p.add_argument("--after", type=int, default=0)
    p.add_argument("--run-kind", choices=RUN_KINDS)
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("watch", help="stop the run cleanly after its Nth scored round")
    run_args(p)
    watch_args(p)
    p.add_argument("--once", action="store_true", help="check once (exit 3 when not ready)")
    p.add_argument("--poll", type=float, default=30.0)
    p.add_argument("--mode", choices=("auto", "local", "remote"), default="auto",
                   help="local: signal from here (inside the run job); remote: srun stop on the run's node")
    p.add_argument("--final-wait", type=float, default=7200.0, help="seconds to wait for final_result.json")
    p.add_argument("--max-attempts", type=int, default=10)
    p.add_argument("--log", help="also append the watcher's JSON lines to this file")
    p.set_defaults(func=cmd_watch)

    p = sub.add_parser("stop", help="on the run's node: check, find the Agent and end it (used by watch)")
    run_args(p)
    watch_args(p)
    p.set_defaults(func=cmd_stop)

    p = sub.add_parser("sample", help="append node samples (GPU, CPU, memory, disks) to a JSON lines file")
    p.add_argument("--out", required=True)
    p.add_argument("--interval", type=float, default=60.0)
    p.add_argument("--count", type=int)
    p.add_argument("--duration", type=float)
    p.add_argument("--disk", action="append", help="a path whose file system is sampled (repeatable)")
    p.add_argument("--nvidia-smi", default="nvidia-smi")
    p.add_argument("--run-dir", help="add the run's lease summary to every sample")
    p.add_argument("--run-record")
    p.add_argument("--logs-leaf")
    p.set_defaults(func=cmd_sample)

    def timeline_args(p):
        p.add_argument("--config", help="monitor configuration (config.example.toml)")
        run_args(p, required=False)
        p.add_argument("--node-tmp", help="the run's node scratch (RSI_HARNESS_NODE_TMP) or a copy of it")
        p.add_argument("--mirror", help="the live monitor's mirror of node scratch (default: <out>/mirror)")
        p.add_argument("--out", help="output directory")
        p.add_argument("--gateway-config", help="the egress gateway's configuration (logs, transcript, budgets)")
        p.add_argument("--image-gate-config", help="the image gate's configuration (its pull log)")
        p.add_argument("--period", type=float, help="digest period in minutes (default 60)")
        p.add_argument("--utc-offset", help="clock of the digests, for example +09:00 (default UTC)")
        p.add_argument("--source", action="append", metavar="NAME=PATTERN",
                       help=f"add a glob to a source ({', '.join(config_mod.SOURCE_KEYS)}); repeatable")
        p.add_argument("--only-sources", action="store_true", help="no derived patterns, only --source and [sources]")

    p = sub.add_parser("report", help="the timeline after the fact: timeline.json and digest.txt")
    timeline_args(p)
    p.add_argument("--since", help="ISO 8601 time or epoch seconds")
    p.add_argument("--until", help="ISO 8601 time or epoch seconds")
    p.add_argument("--json", action="store_true", help="print the whole result as JSON")
    p.add_argument("--print", action="store_true", help="print the digests also when --out is given")
    p.set_defaults(func=cmd_report)

    p = sub.add_parser("live", help="the timeline as the run goes on, with alerts and a digest per period")
    timeline_args(p)
    p.add_argument("--poll", type=float, default=30.0)
    p.add_argument("--sample", action="store_true", help="sample this node every [sampler] interval_sec")
    p.add_argument("--duration", type=float)
    p.add_argument("--polls", type=int)
    p.set_defaults(func=cmd_live)
    return top


def main(argv=None) -> int:
    args = parser().parse_args(argv)
    try:
        return args.func(args)
    except (config_mod.ConfigError, ValueError) as error:
        print(f"monitor: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
