"""Command line of the egress gateway (see README.md).

    python setup/egress_gateway serve --config FILE
    python setup/egress_gateway check --config FILE
    python setup/egress_gateway chatgpt-status --config FILE
    python setup/egress_gateway keygen --out FILE
    python setup/egress_gateway pubkey --config FILE
    python setup/egress_gateway token --name NAME --role work|operator
    python setup/egress_gateway export-shingles --config FILE --out FILE
    python setup/egress_gateway report --config FILE
    python setup/egress_gateway census --config FILE [--label LABEL ...]
    python setup/egress_gateway transcript (--config FILE | --dir DIR) [--follow] [--exchanges]
                                           [--after SESSION N] [--summary]
"""
from __future__ import annotations

import argparse
import asyncio
import json
import secrets
import sys
import time
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    __package__ = "egress_gateway"

from egress_gateway import chatgpt  # noqa: E402
from egress_gateway import config as config_mod  # noqa: E402
from egress_gateway import policy as policy_mod  # noqa: E402
from egress_gateway import signing, state  # noqa: E402


def cmd_serve(args):
    from egress_gateway.server import serve
    asyncio.run(serve(config_mod.Config(args.config)))
    return 0


def cmd_check(args):
    cfg = config_mod.Config(args.config)
    pol = policy_mod.DataPolicy(cfg.data_policy, cfg.build_assets, cfg.judge_policy)
    signer = signing.load_signer(cfg.signing_key_file)
    teachers = {}
    for name, tcfg in cfg.teachers.items():
        teacher = pol.api_teacher(name)
        if teacher is None:
            teachers[name] = "no API route in the data policy (unknown teacher, or a staged teacher without one): calls are refused"
            continue
        missing = [m for m in teacher["models"] if m not in tcfg.models]
        teachers[name] = {"enabled_by_policy": pol.teacher_enabled(teacher), "unmapped_models": missing,
                          "provider_pin": tcfg.provider_pin, "require_provider": tcfg.require_provider,
                          "budget_tokens": tcfg.budget_tokens, "budget_usd": tcfg.budget_usd,
                          "priced_models": sorted(tcfg.prices),
                          "serves": pol.teacher_enabled(teacher) and not missing and bool(tcfg.budget_tokens)}
        if not tcfg.budget_tokens:
            teachers[name]["warning"] = "no local budget_tokens: the route serves no call"
    for name in pol.api_teacher_names():
        teachers.setdefault(name, "listed in the data policy but not configured: calls are refused")
    for name, teacher in pol.teachers.items():
        if pol.api_teacher(name) is None:
            teachers.setdefault(name, "staged teacher without an API route: no gateway route")
    print(json.dumps({"policy_sha256": pol.sha256, "key_id": signer.key_id, "public_key": signer.public_key.hex(),
                      "tls": bool(cfg.tls_cert), "agent": cfg.agent_enabled and cfg.agent_provider,
                      "agent_auth": cfg.agent_enabled and cfg.agent_auth, "hf": cfg.hf_enabled,
                      "hf_models": cfg.hf_enabled and cfg.hf_models, "hf_previews": bool(cfg.hf_enabled and cfg.hf_viewer),
                      "license_classes": pol.data["license_classes"]["enabled"], "dataset_licenses": len(pol.dataset_licenses),
                      "pypi": cfg.pypi_enabled, "pypi_deny": pol.pypi_deny, "arxiv": cfg.arxiv_enabled,
                      "teachers": teachers, "gate_open": cfg.gate_open(), "tokens": [(n, r) for n, _, r in cfg.tokens],
                      "transcript": bool(cfg.agent_enabled and cfg.transcript_enabled),
                      **({"capacity_retry": cfg.agent_capacity_retry.describe()}
                         if cfg.agent_enabled and cfg.agent_provider == "openai" else {}),
                      # only with a ChatGPT login: what may be shown of it (check reads it, takes no lock and
                      # never refreshes it)
                      **({"allowed_models": cfg.agent_allowed_models or None,
                          "chatgpt": chatgpt.describe(chatgpt.load_auth_file(cfg.agent_auth_file))}
                         if cfg.agent_enabled and cfg.agent_auth == "chatgpt" else {})},
                     indent=1))
    return 0


def _lock_holder(auth_file):
    try:
        text = Path(str(auth_file) + chatgpt.LOCK_SUFFIX).read_text()[:200].strip()
    except (OSError, UnicodeDecodeError):
        return None
    return text if text and all(c.isalnum() or c in " .-_" for c in text) else None


def cmd_chatgpt_status(args):
    """The ChatGPT login's state for a watchdog: expiry, last_refresh, the gateway's last refresh and usage events.

    Reads the login file and the events log only (never refreshes, never prints a value). Exit 0 when the
    access token is still valid and the gateway has not marked the refresh token dead, 1 otherwise, 2 when
    the configuration has no ChatGPT login or the file cannot be read.
    """
    cfg = config_mod.Config(args.config, read_secrets=False)
    if not (cfg.agent_enabled and cfg.agent_auth == "chatgpt"):
        print(json.dumps({"ok": False, "error": "the agent route of this configuration has no ChatGPT login"}))
        return 2
    try:
        data = chatgpt.load_auth_file(cfg.agent_auth_file)
    except chatgpt.AuthFileError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}))
        return 2
    out = chatgpt.describe(data, time.time())
    rows = state.read_jsonl(Path(cfg.state_dir) / "logs" / "events.jsonl")
    starts = [i for i, r in enumerate(rows) if r.get("event") == "start"]
    since = rows[starts[-1]:] if starts else rows  # this gateway process (the dead mark lives in its memory)

    def last(name, rows=rows):
        found = [r for r in rows if r.get("event") == name]
        return found[-1] if found else None

    refresh = last("chatgpt_refresh", since)
    failed, persisted = last("chatgpt_persist_failed", since), last("chatgpt_persisted", since)
    out["gateway"] = {"last_start": since[0].get("ts") if starts else None, "last_refresh_event": refresh,
                      "last_usage": last("chatgpt_usage"), "last_rate_limited": last("chatgpt_rate_limited"),
                      "last_upstream_401": last("chatgpt_upstream_401", since),
                      "last_refresh_suppressed": last("chatgpt_refresh_suppressed", since),
                      # host and pid the serving gateway wrote into the lock file (read only, the lock is not tried)
                      "lock_holder": _lock_holder(cfg.agent_auth_file),
                      # rotated tokens held only in the gateway's memory: a restart now would lose the login
                      "persist_failed": bool(failed and (not persisted or persisted["ts"] < failed["ts"]))}
    out["dead"] = bool(refresh and refresh.get("ok") is False and refresh.get("permanent"))
    left = out["access_seconds_left"]
    out["ok"] = bool(left is not None and left > 0 and out["refresh_token_present"] and not out["dead"])
    print(json.dumps(out, indent=1, sort_keys=True))
    return 0 if out["ok"] else 1


def cmd_keygen(args):
    signer = signing.generate_key_file(args.out)
    print(json.dumps({"public_key": signer.public_key.hex(), "key_id": signer.key_id}))
    return 0


def cmd_pubkey(args):
    cfg = config_mod.Config(args.config, read_secrets=False)
    signer = signing.load_signer(cfg.signing_key_file)
    print(signer.public_key.hex())
    return 0


def cmd_token(args):
    token = secrets.token_urlsafe(32)
    print(json.dumps({"token": token, "config_entry": {"name": args.name, "sha256": config_mod.token_sha256(token),
                                                       "role": args.role}}))
    return 0


def cmd_export(args):
    cfg = config_mod.Config(args.config, read_secrets=False)
    print(json.dumps(state.export_complete_log(cfg.state_dir, args.out)))
    return 0


def cmd_report(args):
    cfg = config_mod.Config(args.config, read_secrets=False)
    root = Path(cfg.state_dir)
    teacher_rows = state.read_jsonl(root / "logs" / "teacher.jsonl")
    spent = {}
    spent_usd = {}
    calls = {}
    for row in teacher_rows:
        if isinstance(row.get("charged"), int):
            spent[row.get("teacher")] = spent.get(row.get("teacher"), 0) + row["charged"]
        if type(row.get("charged_usd")) in (int, float):
            spent_usd[row.get("teacher")] = round(spent_usd.get(row.get("teacher"), 0.0) + row["charged_usd"], 6)
        if row.get("event") == "call":
            calls[row["teacher"]] = calls.get(row["teacher"], 0) + 1
    tools = state.read_jsonl(root / "logs" / "agent-tools.jsonl")
    agent_rows = state.read_jsonl(root / "logs" / "agent.jsonl")
    hf_rows = state.read_jsonl(root / "logs" / "hf.jsonl")
    files = state.read_jsonl(root / "files.jsonl")
    pypi_rows = state.read_jsonl(root / "logs" / "pypi.jsonl")
    out = {
        "agent_completions": len(agent_rows),
        "agent_unlogged": sum(1 for r in agent_rows if r.get("unlogged")),
        "provider_tools": {a: sum(1 for r in tools if r.get("action") == a)
                           for a in ("stripped", "refused", "path_refused", "model_refused", "effort_refused",
                                     "service_tier_refused", "method_refused", "ws_message_refused",
                                     "duplicate_key_refused")},
        "file_receipts": len(files),
        "model_file_receipts": sum(1 for r in files if (r.get("identity") or [None])[0] == "model"),
        "datasets_fetched": len({tuple(r["identity"][1:3]) for r in files if (r.get("identity") or [None])[0] == "dataset"}),
        "hf_discovery_requests": sum(1 for r in hf_rows if r.get("event") == "discovery"),
        "hf_preview_requests": sum(1 for r in hf_rows if r.get("event") == "preview"),
        "pypi_files": sum(1 for r in pypi_rows if r.get("kind") == "file" and r.get("status") == 200),
        "pypi_refused": sum(1 for r in pypi_rows if r.get("refused")),
        "arxiv_requests": len(state.read_jsonl(root / "logs" / "arxiv.jsonl")),
        "teacher_calls": calls, "teacher_spent_tokens": spent, "teacher_spent_usd": spent_usd,
        "pypi_asof_files": sum(1 for r in state.read_jsonl(root / "logs" / "pypi-asof.jsonl") if r.get("kind") == "file"),
        "tunnels": sum(1 for r in state.read_jsonl(root / "logs" / "connect.jsonl") if r.get("event") in ("tunnel", "forward")),
    }
    if cfg.transcript_dir is not None:
        from egress_gateway import transcript
        out["transcript"] = transcript.summary(cfg.transcript_dir)
    print(json.dumps(out, indent=1, sort_keys=True))
    return 0


def cmd_transcript(args):
    """Print the agent route transcript as JSON lines (records, or finished exchanges with --exchanges)."""
    from egress_gateway import transcript
    if args.dir:
        directory = Path(args.dir)
    else:
        cfg = config_mod.Config(args.config, read_secrets=False)
        if cfg.transcript_dir is None:
            print("the configuration names no agent.transcript.dir", file=sys.stderr)
            return 2
        directory = cfg.transcript_dir
    if args.summary:
        print(json.dumps(transcript.summary(directory), indent=1, sort_keys=True))
        return 0
    records = transcript.iter_records(directory, follow=args.follow, after=tuple(args.after) if args.after else None)
    items = transcript.assemble(records) if args.exchanges else records
    try:
        for item in items:
            sys.stdout.write(json.dumps(item, ensure_ascii=False, sort_keys=True) + "\n")
            sys.stdout.flush()
    except (BrokenPipeError, KeyboardInterrupt):
        return 0
    return 0


def cmd_census(args):
    """Per label (the verify sandbox's instance id): hosts reached with bytes, and index files fetched."""
    cfg = config_mod.Config(args.config, read_secrets=False)
    root = Path(cfg.state_dir)
    wanted = set(args.label or [])
    out = {}

    def entry(label):
        return out.setdefault(label, {"targets": {}, "files": {}, "pages": 0, "refused_files": 0})

    for row in state.read_jsonl(root / "logs" / "connect.jsonl"):
        label = row.get("label") or "-"
        if row.get("kind") not in ("tunnel", "forward") or (wanted and label not in wanted):
            continue
        target = entry(label)["targets"].setdefault(row.get("target") or "?", {
            "tunnels": 0, "forwards": 0, "refused": 0, "sent": 0, "received": 0})
        if row.get("status") == 200:
            target["tunnels" if row["kind"] == "tunnel" else "forwards"] += 1
            target["sent"] += int(row.get("sent") or 0)
            target["received"] += int(row.get("received") or 0)
        else:
            target["refused"] += 1
    for row in state.read_jsonl(root / "logs" / "pypi-asof.jsonl"):
        label = row.get("label") or "-"
        if wanted and label not in wanted:
            continue
        if row.get("kind") == "file" and row.get("method", "GET") == "GET":
            if row.get("status") == 200:
                entry(label)["files"][row["filename"]] = row.get("sha256")
            else:
                entry(label)["refused_files"] += 1
        elif row.get("kind") == "page":
            entry(label)["pages"] += 1
    print(json.dumps(out, indent=1, sort_keys=True))
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(prog="egress_gateway", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("serve", "check", "pubkey", "report", "chatgpt-status"):
        p = sub.add_parser(name)
        p.add_argument("--config", required=True)
    p = sub.add_parser("keygen")
    p.add_argument("--out", required=True)
    p = sub.add_parser("token")
    p.add_argument("--name", required=True)
    p.add_argument("--role", required=True, choices=sorted(config_mod.ROLES))
    p = sub.add_parser("export-shingles")
    p.add_argument("--config", required=True)
    p.add_argument("--out", required=True)
    p = sub.add_parser("census")
    p.add_argument("--config", required=True)
    p.add_argument("--label", action="append")
    p = sub.add_parser("transcript")
    where = p.add_mutually_exclusive_group(required=True)
    where.add_argument("--config")
    where.add_argument("--dir")
    p.add_argument("--follow", action="store_true", help="wait for new records, like tail -F")
    p.add_argument("--exchanges", action="store_true", help="one object per finished exchange instead of records")
    p.add_argument("--after", nargs=2, type=int, metavar=("SESSION", "N"), help="start after this record")
    p.add_argument("--summary", action="store_true", help="sessions, segments, bytes and exchanges")
    args = parser.parse_args(argv)
    return {"serve": cmd_serve, "check": cmd_check, "keygen": cmd_keygen, "pubkey": cmd_pubkey, "token": cmd_token,
            "export-shingles": cmd_export, "report": cmd_report, "census": cmd_census,
            "transcript": cmd_transcript, "chatgpt-status": cmd_chatgpt_status}[args.command](args)


if __name__ == "__main__":
    raise SystemExit(main())
