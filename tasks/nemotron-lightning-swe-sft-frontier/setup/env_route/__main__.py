"""Command line of the environment route (see README.md).

    python setup/env_route serve --config FILE
    python setup/env_route check --config FILE [--aes]
    python setup/env_route keygen --out FILE
    python setup/env_route token --name NAME --role gateway|operator
    python setup/env_route pubkey --config FILE
    python setup/env_route round on|off|status --config FILE
    python setup/env_route status --config FILE

``check`` reads files only (no Daytona or E2B, gateway or model call); with ``--aes``
it also loads the AutoEnvScaling settings and compares the installed fork
tree with its pin. ``serve`` runs the same check first (without ``--aes``)
and refuses to start while it reports a problem. Nothing here prints a
secret.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import secrets
import signal
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    __package__ = "env_route"

from env_route import config as config_mod  # noqa: E402
from env_route import contamination, screens  # noqa: E402

TASK_ROOT = Path(__file__).resolve().parents[2]
RL_PINS = TASK_ROOT / "environment" / "rl" / "rl-pins.json"


def make_route(cfg):
    from egress_gateway.signing import load_signer
    from env_route import aes_adapter, imaging, sources
    from env_route.service import Route
    ports, _, converters = aes_adapter.build_ports(cfg)
    gate = imaging.GateAdmission.from_config(cfg.gate_config)
    source = None
    if cfg.gateway_url:
        source = sources.GatewaySource(cfg.gateway_url, cfg.secret(cfg.gateway_token_file, "gateway operator token"),
                                       cfg.gateway_public_key, cafile=cfg.gateway_cafile)
    heldout = contamination.HeldOut.from_tars(cfg.heldout_tb21, cfg.heldout_swe)
    scr = screens.D153Screens(integrity_path=cfg.integrity, policy_path=cfg.data_policy,
                              protected_table=cfg.protected_table, agent_log=cfg.agent_log,
                              unscanned_allow=cfg.unscanned_allow)
    return Route(cfg, ports=ports, signer=load_signer(cfg.signing_key_file), heldout=heldout, screens=scr,
                 gate_admission=gate, gateway_source=source, converters=converters)


async def serve(cfg):
    from env_route.server import RouteServer
    problems, _ = check(cfg)
    if problems:
        raise ServeRefused(problems)
    route = await make_route(cfg).start()
    server = await RouteServer(cfg, route).start()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    print(json.dumps({"listening": server.port, "key_id": route.signer.key_id}), flush=True)
    await stop.wait()
    await server.close()
    await route.close()


class ServeRefused(Exception):
    def __init__(self, problems):
        super().__init__("; ".join(problems))
        self.problems = problems


def key_digest(path):
    try:
        return hashlib.sha256(Path(path).read_text().strip().encode()).hexdigest()
    except OSError:
        return None


def check(cfg, with_aes=False):
    """Offline checks of a route configuration: [problems] and a summary (no secret is printed)."""
    from egress_gateway.signing import load_signer
    problems = []
    out = {"route": cfg.route, "model": cfg.model, "effort": cfg.effort, "max_live": cfg.max_live,
           "max_live_during_round": cfg.max_live_during_round, "child_reserve": cfg.child_reserve}
    try:
        out["key_id"] = load_signer(cfg.signing_key_file).key_id
    except Exception as exc:  # noqa: BLE001
        problems.append(f"receipt key: {type(exc).__name__}")
    name = {"daytona": "Daytona", "e2b": "E2B"}[cfg.provider]
    unit = config_mod.PROVIDERS[cfg.provider]
    out["sandbox_provider"] = cfg.provider
    for path, what in ((cfg.proposer_token_file, "proposer gateway token"),
                       (cfg.key_file, f"admission {name} key"),
                       (cfg.proposer_key_file, f"proposer {name} key")):
        try:
            cfg.secret(path, what)
        except config_mod.ConfigError as exc:
            problems.append(str(exc))
    if cfg.base_url_file is None or not Path(cfg.base_url_file).is_file():
        problems.append("proposer.base_url_file names no file (the proposer gateway's agent route URL)")
    # Any key of a Daytona organization can exec into any of its sandboxes (measured 2026-10-30), and any key of
    # an E2B team can connect to any sandbox of its team. So neither route key may be a key of the organization
    # that runs Work and the Judge, and the proposer's key (which reaches its sandbox, with open internet) may not
    # be a key of the admission organization (validation and offline trials, the builder).
    if cfg.shared_team:
        # The operator's decision D3 (b) of 2026-11-08: one E2B team for the route, Work and the Judge, kept
        # apart by tags only. Reported, not refused; the team must still be named.
        out["team_isolation"] = "shared team, tags only (operator decision D3, 2026-11-08)"
        if not cfg.organization:
            problems.append(f"{cfg.provider}.{unit} names no {unit} (the shared team)")
    else:
        own = key_digest(cfg.key_file) if cfg.key_file else None
        prop = key_digest(cfg.proposer_key_file) if cfg.proposer_key_file else None
        if not cfg.work_key_files:
            problems.append(f"{cfg.provider}.work_key_files lists no Work or Judge key to compare with "
                            f"({unit} isolation)")
        for path in cfg.work_key_files:
            work = key_digest(path)
            if own is not None and work == own:
                problems.append(f"the route's admission {name} key is a Work or Judge key; the route needs {unit}s "
                                "of its own")
            if prop is not None and work == prop:
                problems.append(f"the route's proposer {name} key is a Work or Judge key; the route needs {unit}s "
                                "of its own")
        if own is not None and own == prop:
            problems.append(f"the proposer's {name} key is the admission key; the proposer needs an {unit} of its "
                            "own, apart from admission and the image builder")
        if not cfg.organization:
            problems.append(f"{cfg.provider}.{unit} names no {unit} (the route's admission {unit}, never "
                            "Work's and the Judge's)")
        if not cfg.proposer_organization:
            problems.append(f"{cfg.provider}.proposer.{unit} names no {unit} (the proposer's own)")
        elif cfg.proposer_organization == cfg.organization:
            problems.append(f"{cfg.provider}.proposer.{unit} is the admission {unit}; a proposer key could then "
                            "exec into admission trials and the image builder")
    if cfg.route == "chatgpt":
        try:
            from egress_gateway import chatgpt
            info = chatgpt.describe(chatgpt.load_auth_file(cfg.chatgpt_auth_file))
            out["login"] = {k: info.get(k) for k in ("plan_type", "access_seconds_left", "refresh_token_present")}
            if info.get("plan_type") not in cfg.allowed_plans:
                problems.append(f"the proposer login's plan type is {info.get('plan_type')!r}")
        except Exception as exc:  # noqa: BLE001
            problems.append(f"the proposer login: {exc}")
    try:
        held = contamination.HeldOut.from_tars(cfg.heldout_tb21, cfg.heldout_swe)
        out["heldout"] = held.describe()
        if held.counts != {"tb21": 89, "swe": 500}:
            problems.append(f"the held out sets are {held.counts}, not 89 and 500 tasks")
    except Exception as exc:  # noqa: BLE001
        problems.append(f"held out index: {type(exc).__name__}: {exc}")
    try:
        out["screens"] = screens.D153Screens(integrity_path=cfg.integrity, policy_path=cfg.data_policy,
                                             protected_table=cfg.protected_table, agent_log=cfg.agent_log,
                                             unscanned_allow=cfg.unscanned_allow).describe()
        if cfg.protected_table is None or cfg.agent_log is None:
            problems.append("admission.protected_table and admission.agent_log are required for the d153 screens")
    except Exception as exc:  # noqa: BLE001
        problems.append(f"screens: {type(exc).__name__}: {exc}")
    if cfg.gate_config is None:
        problems.append("image.gate_config names no image gate configuration")
    else:
        try:
            from env_route import imaging
            gate = imaging.GateAdmission.from_config(cfg.gate_config, reader=object())
            if cfg.registry not in gate.policy.registries:
                problems.append("image.registry is not an upstream registry of the image gate")
            out["gate_host_set"] = bool(gate.gate_host)
        except Exception as exc:  # noqa: BLE001
            problems.append(f"image gate: {type(exc).__name__}: {exc}")
    if not cfg.namespace:
        problems.append("image.namespace is empty")
    if cfg.builder != "command" and (not cfg.builder_image or not cfg.push_command):
        problems.append(f"the {name} builder needs image.builder_image and image.push_command (the operator host "
                        "pushes the tarball it builds)")
    if cfg.sources and not (cfg.gateway_url and cfg.gateway_public_key and cfg.gateway_token_file):
        problems.append("build sources need gateway.url, gateway.public_key and gateway.operator_token_file")
    if with_aes:
        problems += check_aes(cfg, out)
    return problems, out


def check_aes(cfg, out):
    problems = []
    pins = json.loads(RL_PINS.read_text())["autoenvscaling"]
    allowed = {pins["tree_sha256"], pins["patched_tree_sha256"]}
    if cfg.aes_tree_sha256 and cfg.aes_tree_sha256 not in allowed:
        problems.append("aes.tree_sha256 is not the pinned fork tree")
    try:
        import autoenvscaling
        sys.path.insert(0, str(TASK_ROOT / "environment" / "tools"))
        from build import tree_files_digest
        root = Path(cfg.aes_root) if cfg.aes_root else Path(autoenvscaling.__file__).resolve().parents[1]
        found = tree_files_digest(root) if (root / "autoenvscaling").is_dir() else None
        out["aes_tree_sha256"] = found
        if found not in allowed:
            problems.append("the installed AutoEnvScaling tree is not the pinned 720d5d9 tree")
        from env_route import aes_adapter
        aes_adapter.load_settings(cfg, "")
    except Exception as exc:  # noqa: BLE001
        problems.append(f"AutoEnvScaling: {type(exc).__name__}: {exc}")
    return problems


def main(argv=None):
    parser = argparse.ArgumentParser(prog="env_route", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("serve", "pubkey", "status"):
        sub.add_parser(name).add_argument("--config", required=True)
    p = sub.add_parser("check")
    p.add_argument("--config", required=True)
    p.add_argument("--aes", action="store_true")
    p = sub.add_parser("keygen")
    p.add_argument("--out", required=True)
    p = sub.add_parser("token")
    p.add_argument("--name", required=True)
    p.add_argument("--role", required=True, choices=config_mod.ROLES)
    p = sub.add_parser("round")
    p.add_argument("state", choices=["on", "off", "status"])
    p.add_argument("--config", required=True)
    args = parser.parse_args(argv)
    if args.command == "keygen":
        from egress_gateway.signing import generate_key_file
        signer = generate_key_file(args.out)
        print(json.dumps({"public_key": signer.public_key.hex(), "key_id": signer.key_id}))
        return 0
    if args.command == "token":
        token = secrets.token_urlsafe(32)
        print(json.dumps({"token": token, "config_entry": {"name": args.name, "sha256": config_mod.token_sha256(token),
                                                           "role": args.role}}))
        return 0
    cfg = config_mod.Config(args.config, read_secrets=args.command == "serve")
    if args.command == "serve":
        try:
            asyncio.run(serve(cfg))
        except ServeRefused as exc:
            print(json.dumps({"ok": False, "serve": "refused", "problems": exc.problems}, indent=1), file=sys.stderr)
            return 1
        return 0
    if args.command == "pubkey":
        from egress_gateway.signing import load_signer
        signer = load_signer(cfg.signing_key_file)
        print(json.dumps({"public_key": signer.public_key.hex(), "key_id": signer.key_id}))
        return 0
    if args.command == "round":
        from env_route.sandboxes import RoundSignal
        signal_file = RoundSignal(cfg.round_signal_file)
        if args.state != "status":
            signal_file.set(args.state == "on")
        print(json.dumps({"round": signal_file.active()}))
        return 0
    if args.command == "status":
        from env_route.budget import Budget
        root = Path(cfg.state_dir)
        counts = {}
        for path in sorted((root / "chains").glob("chn-*.json")):
            state = json.loads(path.read_text())["status"]
            counts[state] = counts.get(state, 0) + 1
        print(json.dumps({"chains": counts, "budget": Budget(cfg.budget, root / "logs" / "budget.jsonl").status(),
                          "environments": len(list((root / "environments").glob("env-*")))}, indent=1))
        return 0
    problems, out = check(cfg, with_aes=args.aes)
    print(json.dumps({**out, "problems": problems, "ok": not problems}, indent=1, sort_keys=True))
    return 0 if not problems else 1


if __name__ == "__main__":
    raise SystemExit(main())
