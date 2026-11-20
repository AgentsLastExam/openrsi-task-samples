#!/usr/bin/env python3
"""Scenarios A to C of DESIGN_v3 12.1 item 5 on the M1 rig.

Each scenario runs inside a rig Slurm job against the rig broker endpoint
(``job.py`` step ``scenario-a``, ``scenario-b``, ``scenario-c``), runs its
trials through the production shard path (``trial.py``: configgen, the
hooks of ``register.install``, NeMo Evaluator's own CLI in process, the d153
backend built by hook H1 with the WP4 layers, the WP5 mirror and the WP3
relay) and writes ``scenario-<X>.json`` with one entry per check: ``pass``
or ``fail`` with its evidence, or ``blocked`` naming the work package whose
code is missing. A blocked check is never reported as passed, and a
scenario never ends green without running its checks.

A, one SWE-bench Verified instance (trials ``a-main``, ``a-t3``, ``a-t6``):
OpenHands against the stub (reasoning field, tool calls, a 400 context
error) through relayd and the real NeMo Evaluator proxy with the d153
hooks; patches applied; diff captured; offline verify through the mirror
gives the expected reward; T3 to T8 of DESIGN_v3 5.7 (T6 with a test only
short agent timeout, never a measurement).
B, one TB2.1 task (trial ``b``): Terminus 2 with the NeMo Evaluator patches
against the stub, summarization on a 400 context error, stdout and stderr
separate, capture bytes per episode.
C, relay faults in one OpenHands trial (trial ``c``): a stream gap recovered
by RESEND, relayd killed and restarted while a call is in flight, an
oversized response through option B.

The check functions read only the trials' ``trial.json`` documents, so they
are tested offline with synthetic trials (``setup/tests/test_m1_rig.py``).
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from common import Results, log, stamp  # noqa: E402

PLUGS = {
    "WP1": ("d153nel.register", "d153nel.configgen", "d153nel.entry"),
    "WP2": ("d153nel.backend",),
    "WP3": ("d153nel.relay.channel",),
    "WP4": ("d153nel.layers",),
    "WP5": ("d153nel.pymirror",),
}
LIB_PARENT = HERE.parent.parent / "environment" / "tools"
TRIALS = {"A": ("a-main", "a-t3", "a-t6"), "B": ("b",), "C": ("c",)}
NEEDS = {"A": ("WP1", "WP2", "WP3", "WP4", "WP5"), "B": ("WP1", "WP2"), "C": ("WP1", "WP2", "WP3", "WP4", "WP5")}
TRIAL_TIMEOUT = 2400
LEDGER_TAG = "d153_ledger_tag"
TESTBED_PYTHON = "/opt/miniconda3/envs/testbed/bin/python"
NO_SHIM = "System python3 is >=3.12, no shim needed"
OPTION_A_MAX = 48_750


def _module_file(name: str) -> Path:
    return LIB_PARENT.joinpath(*name.split(".")).with_suffix(".py")


def available(wp: str) -> tuple[bool, list[str]]:
    """Whether the work package's modules are in the tree (checked by file,
    so nothing is imported here)."""
    missing = [name for name in PLUGS[wp] if not _module_file(name).is_file()
               and not (_module_file(name).with_suffix("") / "__init__.py").is_file()]
    return not missing, missing


def blocked(results: Results, check: str, *wps: str) -> None:
    missing = {wp: available(wp)[1] for wp in wps if not available(wp)[0]}
    results.add(check, None, status="blocked", missing=missing)


# Trials.


def run_trials(kinds, out: Path) -> dict:
    """Run each trial as its own shard process (the NeMo Evaluator venv's
    Python, which runs this file) and load its ``trial.json``."""
    trials = {}
    for kind in kinds:
        target = out / kind
        log(f"trial {kind}: starting")
        with open(out / f"{kind}.log", "w") as stream:
            try:
                code = subprocess.run([sys.executable, str(HERE / "trial.py"), kind, "--out", str(target)],
                                      stdout=stream, stderr=subprocess.STDOUT, cwd=str(HERE),
                                      timeout=TRIAL_TIMEOUT).returncode
            except subprocess.TimeoutExpired:
                code = "timeout"
        path = target / "trial.json"
        trials[kind] = json.loads(path.read_text()) if path.exists() else {"error": f"no trial.json (exit {code})"}
        trials[kind]["exit"] = code
        log(f"trial {kind}: exit {code}")
    return trials


# Helpers over trial documents.


def first_result(trial: dict) -> dict:
    return (trial.get("results") or [{}])[0]


def events(trial: dict, kind: str, phase: str | None = None) -> list[dict]:
    return [e for e in trial.get("sandbox_events", []) if e.get("event") == kind
            and (phase is None or e.get("phase") == phase)]


def relay_stats(trial: dict) -> dict:
    for event in events(trial, "stop", "agent"):
        if event.get("relay"):
            return event["relay"]
    return {}


def observed(trial: dict, phase: str) -> dict:
    return next((s for s in (trial.get("observer") or {}).get("sandboxes", []) if s.get("phase") == phase), {})


def expected_chain(manifest: dict, scaffold: str) -> list[str]:
    """The recorded proxy chain of the scaffold with the ledger tag where
    NeMo Evaluator's own appends put it (before payload_modifier)."""
    chain = list(manifest["proxy_interceptors"][scaffold])
    chain.insert(chain.index("payload_modifier"), LEDGER_TAG)
    return chain


def hooks_ok(trial: dict) -> bool:
    hooks = trial.get("hooks") or {}
    return (hooks.get("hooks") == ["H1", "H2", "H3", "H4"] and (hooks.get("nel_files") or 0) > 0
            and (hooks.get("harbor_files") or 0) > 0 and (hooks.get("gym_files") or 0) > 0)


def verify_order(trial: dict) -> bool:
    order = (trial.get("execs") or {}).get("order_verify") or []
    return bool(order) and order[0] == "h4" and "test_sh" in order


def ledger_ok(trial: dict, sid: str | None) -> tuple[bool, dict]:
    upstream = trial.get("upstream") or {}
    keys = [line.get("key") for line in trial.get("ledger", [])]
    sids = {line.get("sid") for line in trial.get("ledger", [])}
    ok = (len(keys) == upstream.get("requests") and keys == upstream.get("request_ids")
          and (sid is None or sids == {sid}) and upstream.get("dp_rank_headers") == 0)
    return ok, {"ledger_lines": len(keys), "upstream_requests": upstream.get("requests"), "sids": sorted(map(str, sids))}


ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def first_line(text: str) -> str:
    """The first output line of a terminal observation, without the
    terminal's control sequences (bracketed paste mode switches)."""
    text = ANSI.sub("", text or "")
    return text.strip().splitlines()[0] if text.strip() else ""


def _t7_info(entry: dict) -> object:
    try:
        return json.loads(entry["stdout"].strip().splitlines()[-1])["info"]
    except (KeyError, ValueError, IndexError, TypeError):
        return "unparsed"


# Scenario A.


def checks_a(trials: dict, manifest: dict) -> list[tuple]:
    main, t3, t6 = trials.get("a-main", {}), trials.get("a-t3", {}), trials.get("a-t6", {})
    agent, verify = observed(main, "agent"), observed(main, "verify")
    sid = agent.get("sid")
    stats = relay_stats(main)
    upstream = main.get("upstream") or {}
    result = first_result(main)
    out = []
    swe_chain = expected_chain(manifest, "openhands")
    out.append(("A: hooks H1 to H4 installed by register.install(pins_path) after the pin check (I5)",
                all(hooks_ok(t) for t in (main, t3, t6)), {k: (t.get("hooks") or {}) for k, t in trials.items()}))
    chains = {k: (t.get("observer") or {}).get("proxy_interceptors") for k, t in trials.items()}
    out.append(("A: configgen config (I7) runs the recipe chain plus d153_ledger_tag in the shard proxy",
                all(c == swe_chain for c in chains.values()) and bool(chains),
                {"expected": swe_chain, "observed": chains,
                 "overrides": {k: t.get("overrides") for k, t in trials.items()}}))
    manager = next((e for e in main.get("sandbox_events", []) if e.get("event") == "manager"), {})
    config = manager.get("config") or {}
    out.append(("A: hook H1 built RsiSandboxManager(concurrency, BackendConfig) (I1) with layers, mirror and relay",
                config.get("benchmark") == "swe" and config.get("relay") is True and bool(config.get("layers_dir"))
                and bool(config.get("mirror_dir")) and len(events(main, "layers")) >= 2
                and bool(events(main, "relay", "agent")),
                {"config_keys": sorted(config), "layers_events": [e.get("plan") for e in events(main, "layers")],
                 "relay_hello": [e.get("hello") for e in events(main, "relay")]}))
    execs = main.get("execs") or {}
    shim = (main.get("observer") or {}).get("shim_outputs") or []
    out.append(("A: layers applied: NeMo Evaluator's shim prints no shim needed and Harbor's install check skips "
                "the install",
                any(NO_SHIM in s for s in shim) and execs.get("install_check_rc") == [0]
                and execs.get("sdk_installs") == 0,
                {"shim": shim, "install_check_rc": execs.get("install_check_rc"),
                 "sdk_installs": execs.get("sdk_installs")}))
    patches = (main.get("observer") or {}).get("patch_outputs") or []
    out.append(("A: NeMo Evaluator's OpenHands runtime patches applied",
                bool(patches) and all(p.get("rc") == 0 and "not found" not in p.get("out", "") for p in patches),
                {"patch_outputs": patches}))
    # Forwarded paths (what the channel posted) and relayd's own answers or
    # refusals (the channel's census of local and refused requests).
    paths = main.get("relay_paths") or {}
    census = stats.get("census") or {}
    ledger, ledger_evidence = ledger_ok(main, sid)
    out.append(("A: OpenHands through relayd and the NeMo Evaluator proxy with the d153 hooks",
                agent.get("network") == "none" and agent.get("relay") is True
                and stats.get("calls") == upstream.get("requests") and not stats.get("fault_kinds")
                and stats.get("restarts") == 0 and paths == {"POST /s/<own>/chat/completions": upstream.get("requests")}
                and not census and ledger and (upstream.get("responses_with_reasoning") or 0) >= 3,
                {"agent_network": agent.get("network"), "forwarded_paths": paths, "relay": {k: stats.get(k) for k in (
                    "calls", "restarts", "fault_kinds", "census", "option_a", "option_b", "transit_p50",
                    "transit_p95", "proxy_p50", "relayd_overhead_p50", "uplink_bytes", "downlink_ops", "relayd")},
                 "upstream_statuses": upstream.get("statuses"), **ledger_evidence,
                 "responses_with_reasoning": upstream.get("responses_with_reasoning")}))
    log_lines = main.get("log") or {}
    out.append(("A: the 400 context error ends the OpenHands run as in the reference (agent crash with a diff, "
                "verified on the workspace)",
                (upstream.get("statuses") or {}).get("400") == 1 and bool(log_lines.get("crash_verify"))
                and result.get("reward") is not None,
                {"statuses": upstream.get("statuses"), "crash_verify": log_lines.get("crash_verify"),
                 "agent_raised": log_lines.get("agent_raised"), "attempts": main.get("attempts")}))
    out.append(("A: patch applied by the agent and the workspace diff captured",
                (main.get("captured_diff_equals_gold") or [False])[0] is True,
                {"captured_equals_gold": main.get("captured_diff_equals_gold"),
                 "gold_sha256": main.get("gold_patch_sha256")}))
    out.append(("A: offline verify through the mirror gives the expected reward (gold patch: 1)",
                result.get("reward") == 1.0 and verify.get("network") == "none" and (main.get("mirror_census") or 0) > 0
                and verify_order(main) and (result.get("scoring") or {}).get("test_exit_code") == 0,
                {"reward": result.get("reward"), "scoring": result.get("scoring"), "verify_network": verify.get("network"),
                 "verify_extra_env": verify.get("extra_env_keys"), "mirror_census_lines": main.get("mirror_census"),
                 "order": execs.get("order_verify")}))
    stamp_session = ((result.get("scoring") or {}).get("d153") or {}).get("session")
    attempts = main.get("attempts") or []
    out.append(("A: hook H3 stamped the attempt's session and recorded the attempt; the ledger keys name it",
                stamp_session == sid and sid is not None and [a.get("session") for a in attempts] == [sid] and ledger,
                {"stamp": stamp_session, "sid": sid, "attempts": attempts}))
    report = t3.get("t3") or {}
    out.append(("A: T3 relay transparency (byte equal upstream bodies and client responses)",
                report.get("equal") is True and (report.get("within_run") or {}).get("equal") is True,
                {"within_run": report.get("within_run"),
                 "upstream": {k: (report.get("upstream") or {}).get(k) for k in (
                    "direct", "relayed", "request_bodies_equal", "statuses_equal", "response_bodies_equal",
                    "headers_equal", "client_library", "headers_comparable", "header_differences_by_library",
                    "allowed_header_differences", "mismatches")},
                 "client": {k: (report.get("client") or {}).get(k) for k in (
                     "direct", "relayed", "request_bodies_equal", "statuses_equal", "response_bodies_equal",
                     "headers_equal", "paths_equal", "response_header_names_equal", "client_library",
                     "headers_comparable", "header_differences_by_library", "allowed_header_differences",
                     "mismatches")},
                 "relay": {k: relay_stats(t3).get(k) for k in ("calls", "restarts", "fault_kinds", "census")},
                 "error": report.get("error")}))
    t4 = main.get("t4") or {}
    out.append(("A: T4 connect census in a network none sandbox",
                bool(t4.get("hook_in_run_agent")) and (t4.get("sampler_samples") or 0) > 0
                and not t4.get("unexplained_hosts") and not t4.get("other_outbound_sockets")
                and set(paths) == {"POST /s/<own>/chat/completions"} and not census,
                {"hosts": t4.get("explained"), "unexplained": t4.get("unexplained_hosts"),
                 "dns_sockets": t4.get("dns_sockets"), "other_outbound": t4.get("other_outbound_sockets"),
                 "platform": t4.get("platform_explained"), "platform_sockets": len(t4.get("platform_sockets") or []),
                 "inbound": len(t4.get("inbound_sockets") or []), "processes_with_hook": t4.get("processes_with_hook"),
                 "relay_forwarded_paths": paths, "relay_local_or_refused": census}))
    bash = (main.get("t5_bash") or [""])[0]
    run_agent = next(iter((t4.get("run_agent") or {}).values()), {})
    out.append(("A: T5 environment census of run_agent.py and of the agent's interactive terminal",
                first_line(bash) == TESTBED_PYTHON and str(agent.get("login_path", "")).startswith("/root/.local/bin:")
                and bool(run_agent.get("PATH")),
                {"terminal_first_line": first_line(bash), "terminal": bash[:600],
                 "agent_login_path": agent.get("login_path"), "verify_login_path": verify.get("login_path"),
                 "run_agent_path": run_agent.get("PATH"), "run_agent_keys": run_agent.get("keys")}))
    t6_result, t6_log = first_result(t6), t6.get("log") or {}
    out.append(("A: T6 stall, timeout and SIGTERM flush on the d153 backend (test only timeout, never a measurement)",
                bool(t6_log.get("timed_out")) and bool(t6_log.get("flushed"))
                and [a.get("outcome") for a in t6.get("attempts") or []] == ["solve_timeout"]
                and t6_result.get("reward") == 1.0,
                {"timed_out": t6_log.get("timed_out"), "flushed": t6_log.get("flushed"),
                 "timeout_resolved": t6_log.get("timeout_resolved"), "attempts": t6.get("attempts"),
                 "reward": t6_result.get("reward"), "relay_cancels": relay_stats(t6).get("cancels"),
                 "overrides": t6.get("overrides")}))
    t7 = (main.get("observer") or {}).get("t7") or {}
    bundled, remote = t7.get("bundled") or {}, t7.get("remote") or {}
    out.append(("A: T7 litellm model info for the served id: bundled map (offline sandbox) versus the remote map at T",
                bundled.get("rc") == 0 and remote.get("rc") == 0 and _t7_info(bundled) == _t7_info(remote)
                and _t7_info(bundled) != "unparsed",
                {"model": t7.get("model"), "bundled": _t7_info(bundled), "remote_at_T": _t7_info(remote),
                 "map_sha256": t7.get("map_sha256"), "bundled_stdout": bundled.get("stdout", "")[-400:],
                 "remote_stdout": remote.get("stdout", "")[-400:], "error": t7.get("error")}))
    t8 = main.get("t8") or {}
    setup = {e.get("phase"): e.get("seconds") for e in events(main, "start")}
    out.append(("A: T8 longest command against the 64 KiB argv plus env cap, and per instance setup time",
                t8.get("method_check_rerendered_equals_live") is True and "longest" in t8
                and execs.get("staged") == 0,
                {**t8, "live_argv_bytes_max": execs.get("argv_bytes_max"), "staged_in_trial": execs.get("staged"),
                 "setup_seconds": setup, "layers_seconds": [e.get("seconds") for e in events(main, "layers")]}))
    return out


# Scenario B.


def checks_b(trials: dict, manifest: dict) -> list[tuple]:
    trial = trials.get("b", {})
    agent = observed(trial, "agent")
    upstream = trial.get("upstream") or {}
    result = first_result(trial)
    execs = trial.get("execs") or {}
    out = [("B: hooks and the configgen chain (TB2.1 recipe chain plus d153_ledger_tag)",
            hooks_ok(trial) and (trial.get("observer") or {}).get("proxy_interceptors")
            == expected_chain(manifest, "terminus"),
            {"hooks": trial.get("hooks"), "chain": (trial.get("observer") or {}).get("proxy_interceptors")})]
    out.append(("B: Terminus 2 with the NeMo Evaluator patches completes against the stub (stateful, public)",
                (trial.get("nel") or {}).get("exit") == 0 and result.get("reward") is not None
                and agent.get("network") == "public" and len(events(trial, "start")) == 1,
                {"nel": trial.get("nel"), "reward": result.get("reward"), "scoring": result.get("scoring"),
                 "starts": [(e.get("phase"), e.get("network")) for e in events(trial, "start")],
                 "attempts": trial.get("attempts")}))
    steps = trial.get("stub_log") or []
    out.append(("B: summarization on a 400 context error (summary, questions, answers)",
                (upstream.get("statuses") or {}).get("400") == 2
                and all(name in steps for name in ("summary", "questions", "answers")),
                {"statuses": upstream.get("statuses"), "stub_log": steps}))
    probe = (trial.get("observer") or {}).get("stream_probe")
    out.append(("B: stdout and stderr stay separate",
                probe == ["d153-probe-out\n", "d153-probe-err\n", 7],
                {"probe": probe, "execs": execs.get("count"), "execs_with_stderr": execs.get("with_stderr")}))
    captures = execs.get("capture_bytes_per_episode") or []
    out.append(("B: capture bytes per episode recorded",
                bool(captures) and all(isinstance(c, int) for c in captures),
                {"per_episode": captures, "max": max(captures) if captures else None,
                 "note": "stub driven, so a lower bound; sizes max_exec_output_bytes and max_log_bytes (DESIGN 6.3)"}))
    session = ((result.get("scoring") or {}).get("d153") or {}).get("session")
    ledger, ledger_evidence = ledger_ok(trial, agent.get("sid"))
    out.append(("B: hook H4 before the stateful verify, hook H3 session stamp, ledger keys",
                verify_order(trial) and session == agent.get("sid") and session is not None and ledger,
                {"order": execs.get("order_verify"), "stamp": session, "sid": agent.get("sid"), **ledger_evidence}))
    return out


# Scenario C.


def checks_c(trials: dict, manifest: dict) -> list[tuple]:
    trial = trials.get("c", {})
    stats = relay_stats(trial)
    upstream = trial.get("upstream") or {}
    fired = {f.get("hook"): f for f in trial.get("hooks_fired") or []}
    markers = trial.get("c_markers") or {}
    # Request bodies in the proxy's call order (the ledger tag's sequence
    # number); a call the stub answered late is recorded late.
    by_seq = dict(zip(upstream.get("seq") or [], upstream.get("body_sha256") or [], strict=False))
    calls = [by_seq[n] for n in sorted(k for k in by_seq if isinstance(k, int))]
    repeated = sorted({n for n in range(1, len(calls)) if calls[n] == calls[n - 1]})  # seq n + 1 repeats seq n
    kill_call = (fired.get("kill_relayd") or {}).get("call")
    gap_call = (fired.get("gap") or {}).get("call")
    result = first_result(trial)
    out = [("C: injected stream gap recovered by RESEND",
            (fired.get("gap") or {}).get("ok") is True and (stats.get("gaps") or 0) >= 1
            and (stats.get("resends") or 0) >= 1 and markers.get("after-gap") is True
            and gap_call is not None and len(calls) > gap_call and len(set(calls)) == len(calls) - len(repeated)
            and gap_call not in repeated,
            {"gap_hook": fired.get("gap"), "gaps": stats.get("gaps"), "resends": stats.get("resends"),
             "markers": markers, "calls": len(calls), "repeated_calls": [n + 1 for n in repeated]})]
    killed = (fired.get("kill_relayd") or {}).get("result") or {}
    out.append(("C: relayd killed and restarted while a call was in flight; OpenHands retried the lost call",
                (fired.get("kill_relayd") or {}).get("ok") is True and killed.get("killed") not in (None, "", "[]")
                and (stats.get("restarts") or 0) >= 1 and kill_call is not None and repeated == [kill_call]
                and markers.get("lost-answer") is False,
                {"kill_hook": fired.get("kill_relayd"), "restarts": stats.get("restarts"),
                 "fault_kinds": stats.get("fault_kinds"), "repeated_calls": [n + 1 for n in repeated],
                 "kill_call": kill_call, "markers": markers}))
    sizes = upstream.get("response_bytes") or []
    out.append(("C: oversized response through option B (stage and copy in, confirmed by ACK)",
                (stats.get("option_b") or 0) >= 1 and markers.get("after-oversized") is True
                and "undeliverable" not in (stats.get("fault_kinds") or {}) and max(sizes or [0]) > OPTION_A_MAX,
                {"option_a": stats.get("option_a"), "option_b": stats.get("option_b"),
                 "largest_response_bytes": max(sizes or [0]), "fault_kinds": stats.get("fault_kinds")}))
    out.append(("C: the faulted trial completes (finish) and the offline verify gives reward 1",
                result.get("reward") == 1.0 and [a.get("outcome") for a in trial.get("attempts") or []] == ["none"],
                {"reward": result.get("reward"), "attempts": trial.get("attempts"), "stub_log": trial.get("stub_log")}))
    return out


CHECKS = {"A": checks_a, "B": checks_b, "C": checks_c}


def run_scenario(name: str, results: Results, out: Path, runner=run_trials) -> int:
    missing = [wp for wp in NEEDS[name] if not available(wp)[0]]
    results.add("plug points", None, available={wp: available(wp)[0] for wp in PLUGS})
    if missing:
        blocked(results, f"{name}: full path trials", *NEEDS[name])
        return 0
    manifest = json.loads((HERE / "fixtures" / "manifest.json").read_text())
    trials = runner(TRIALS[name], out)
    for kind, trial in trials.items():
        results.add(f"{name}: trial {kind} ran", trial.get("exit") == 0 and "error" not in trial,
                    exit=trial.get("exit"), error=trial.get("error"), nel=trial.get("nel"),
                    rig_differences=trial.get("rig_differences"),
                    observer_errors=(trial.get("observer") or {}).get("observer_errors"))
    for check, ok, evidence in CHECKS[name](trials, manifest):
        results.add(check, bool(ok), **{"evidence": evidence})
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("scenario", choices=("A", "B", "C"))
    parser.add_argument("--out", required=True)
    args = parser.parse_args(argv)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    results = Results(out / f"scenario-{args.scenario}.json")
    log(f"scenario {args.scenario} at {stamp()}")
    code = run_scenario(args.scenario, results, out)
    states = [item.get("status") for item in results.items]
    log(f"scenario {args.scenario}: {len(results.failed)} failed, {states.count('blocked')} blocked")
    if results.failed:
        return 1
    return code


if __name__ == "__main__":
    sys.exit(main())
