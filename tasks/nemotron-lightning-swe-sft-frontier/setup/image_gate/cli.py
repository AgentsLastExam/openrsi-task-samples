"""Command line of the image gate.

    gate.py serve --config FILE
    gate.py check --config FILE REF [REF ...]
    gate.py audit --config FILE --log LOG [--log LOG ...] [--refs FILE] [--job-log FILE]
                  [--gate-host HOST] [--template-prefix d153] [--out REPORT]
    gate.py build-denylist [--objects DIR ...] [--fetch [--fetch-cache DIR] [--fetch-endpoint R=URL]]
                           [--layers-csv CSV] [--out FILE] [--check]
    gate.py verify-denylist [--denylist FILE]

``check`` and ``audit`` read only local files; ``serve`` talks to the
upstream registries; ``build-denylist --fetch`` reads pinned objects by
digest from their registries.
"""

from __future__ import annotations

import argparse
import json
import signal
import sys
import threading
from pathlib import Path

from . import audit as audit_mod
from . import denylist as denylist_mod
from .config import DEFAULT_DENYLIST, DEFAULT_PINS, load_config
from .policy import Denylist, Policy


def _policy_from_config(path: str) -> tuple[Policy, object]:
    config = load_config(path)
    denylist = Denylist.load(config.denylist)
    if not config.skip_pin_check:
        denylist.check_sources(config.pin_files)
    policy = Policy(
        denylist=denylist,
        registries=frozenset(config.registries),
        mode=config.mode,
        allow=config.allow,
        exceptions=config.exceptions,
        extra_deny_globs=config.extra_deny_globs,
    )
    return policy, config


def cmd_serve(args: argparse.Namespace) -> int:
    from .server import Gate, make_server

    config = load_config(args.config)
    gate = Gate(config)
    server = make_server(gate)
    stop = threading.Event()

    def _stop(signum: int, _frame: object) -> None:
        stop.set()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    scheme = "https" if config.tls_cert else "http"
    print(
        json.dumps({"event": "serving", "listen": f"{scheme}://{config.listen_host}:{server.server_address[1]}",
                    "mode": config.mode, "denylist_sha256": gate.denylist.sha256,
                    "registries": sorted(config.registries), "log": str(config.log_path)}),
        flush=True,
    )
    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        server.server_close()
        gate.log.close()
    return 0


def cmd_check(args: argparse.Namespace) -> int:
    policy, config = _policy_from_config(args.config)
    hosts = list(args.gate_host or ())
    if getattr(config, "public_host", None):
        hosts.append(config.public_host)  # type: ignore[attr-defined]
    refused = 0
    for ref in args.refs:
        result = policy.check_reference(ref, hosts, getattr(config, "path_key", None))
        refused += result.get("decision") == "refused"
        print(json.dumps(result, sort_keys=True))
    return 1 if refused and args.fail_on_refused else 0


def cmd_audit(args: argparse.Namespace) -> int:
    policy, config = _policy_from_config(args.config)
    hosts = list(args.gate_host or ())
    if getattr(config, "public_host", None):
        hosts.append(config.public_host)  # type: ignore[attr-defined]
    refs = audit_mod.read_refs([Path(p) for p in args.refs or ()], [Path(p) for p in args.job_log or ()])
    report = audit_mod.audit(
        policy,
        [Path(p) for p in args.log],
        refs=refs,
        gate_hosts=hosts,
        path_key=getattr(config, "path_key", None),
        template_prefix=args.template_prefix,
        cpus=args.cpus,
        memory_mb=args.memory_mb,
        require_auth=[key for key, registry in config.registries.items()  # type: ignore[attr-defined]
                      if registry.require_auth],
        manifest_dir=config.manifest_cache_dir,  # type: ignore[attr-defined]
    )
    text = json.dumps(report, indent=1, sort_keys=True) + "\n"
    if args.out:
        Path(args.out).write_text(text)
    for line in audit_mod.iter_pull_lines(report):
        print(line)
    return 0 if report["ok"] else 1


def cmd_build(args: argparse.Namespace) -> int:
    endpoints = {}
    for item in args.fetch_endpoint or ():
        registry, sep, url = item.partition("=")
        if not sep:
            raise SystemExit("--fetch-endpoint takes REGISTRY=URL")
        endpoints[registry] = url
    fetcher = denylist_mod.registry_fetcher(endpoints=endpoints) if args.fetch else None
    store = denylist_mod.ObjectStore(
        [Path(p) for p in args.objects or ()], fetcher, Path(args.fetch_cache) if args.fetch_cache else None
    )
    data = denylist_mod.build(
        Path(args.images), Path(args.splits), Path(args.exceptions), store,
        layers_csv=Path(args.layers_csv) if args.layers_csv else None,
        tb_window_hours=args.tb_window_hours,
        min_layer_bytes=args.min_layer_bytes,
    )
    text = denylist_mod.dumps(data)
    out = Path(args.out)
    if args.check:
        same = out.exists() and out.read_text() == text
        print("denylist is up to date" if same else f"denylist differs from {out}")
        return 0 if same else 1
    out.write_text(text)
    images = data["images"]
    print(json.dumps({
        "out": str(out),
        "images": len(images),
        "pending": sorted(t for t, e in images.items() if e["pending"]),
        "content_layers": sum(len(e["content_layers"]) for e in images.values()),
        "tb_without_content_layers": sorted(
            t for t, e in images.items() if e["split"] == "tb21" and not e["content_layers"]),
        "exceptions": len(data["exceptions"]),
        "objects": data["sources"]["objects"]["count"],
    }, sort_keys=True))
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    raw = json.loads(Path(args.denylist).read_text())
    Denylist.from_raw(raw)
    problems = denylist_mod.verify_static(
        raw, Path(args.images), Path(args.splits), Path(args.exceptions)
    )
    for problem in problems:
        print(problem)
    print("denylist consistent" if not problems else f"{len(problems)} problems")
    return 0 if not problems else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="gate.py", description="d153 image gate (pull only registry gate)")
    sub = parser.add_subparsers(dest="command", required=True)

    serve = sub.add_parser("serve", help="run the gate")
    serve.add_argument("--config", required=True)
    serve.set_defaults(func=cmd_serve)

    check = sub.add_parser("check", help="offline decision for image references")
    check.add_argument("--config", required=True)
    check.add_argument("--gate-host", action="append")
    check.add_argument("--fail-on-refused", action="store_true")
    check.add_argument("refs", nargs="+")
    check.set_defaults(func=cmd_check)

    aud = sub.add_parser("audit", help="post run pull audit")
    aud.add_argument("--config", required=True)
    aud.add_argument("--log", action="append", required=True)
    aud.add_argument("--refs", action="append", help="file of references Work used (lines or JSON lines with ref)")
    aud.add_argument("--job-log", action="append", help="harness job log with '<backend> template NAME for REF' lines")
    aud.add_argument("--gate-host", action="append")
    aud.add_argument("--template-prefix", default="d153")
    aud.add_argument("--cpus", type=int, default=4)
    aud.add_argument("--memory-mb", type=int, default=8192)
    aud.add_argument("--out")
    aud.set_defaults(func=cmd_audit)

    pins = {k: str(v) for k, v in DEFAULT_PINS.items()}
    build = sub.add_parser("build-denylist", help="make denylist.json from the pinned tables")
    build.add_argument("--images", default=pins["images_json"])
    build.add_argument("--splits", default=pins["splits_json"])
    build.add_argument("--exceptions", default=pins["exceptions_json"])
    build.add_argument("--objects", action="append", help="directory of registry objects saved by digest")
    build.add_argument("--fetch", action="store_true", help="read missing objects from the pinned registries")
    build.add_argument("--fetch-cache", help="directory to keep fetched objects")
    build.add_argument("--fetch-endpoint", action="append",
                       help="REGISTRY=URL: read that registry's objects from URL instead of https://REGISTRY")
    build.add_argument("--layers-csv")
    build.add_argument("--tb-window-hours", type=float, default=48.0)
    build.add_argument("--min-layer-bytes", type=int, default=160)
    build.add_argument("--out", default=str(DEFAULT_DENYLIST))
    build.add_argument("--check", action="store_true", help="compare with --out instead of writing")
    build.set_defaults(func=cmd_build)

    verify = sub.add_parser("verify-denylist", help="offline consistency with the pinned tables")
    verify.add_argument("--denylist", default=str(DEFAULT_DENYLIST))
    verify.add_argument("--images", default=pins["images_json"])
    verify.add_argument("--splits", default=pins["splits_json"])
    verify.add_argument("--exceptions", default=pins["exceptions_json"])
    verify.set_defaults(func=cmd_verify)

    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
