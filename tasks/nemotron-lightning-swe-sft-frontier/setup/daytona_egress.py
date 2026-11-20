#!/usr/bin/env python3
"""The per launch egress check of Work's network none on Daytona (decision 2
of V3_PLAN.md, "Sandboxes on Daytona", "Network"; WP-v3-7).

Why. Work's network none maps to Daytona's ``network_block_all``, which
holds only while the organization allows per sandbox network settings;
otherwise the organization's own policy replaces it (the harness's sandbox
operator guide at ``b30cbe3``, VERIFIED), and outbound internet is open by
default (measured 2026-10-30). The harness backend passes the setting and
never checks it (``create`` in ``sandbox_daytona.py``, VERIFIED), so a
setting the organization's owner changed after WP-v3-7's measurement would
give Work's sandboxes the internet past the egress gateway and its red
lines without any error (INFERRED). This check runs before every launch,
beside ``daytona_reap.py count``, and refuses the launch unless the network
none of that moment holds.

What. One ephemeral sandbox made the way the broker makes Work's (private,
root, ``network_block_all`` and no allowlist, the grant's 4 vCPU, 8 GiB and
10 GiB; ``daytona_ops.SdkDaytonaOps.create``) from a pinned SWE-bench
Verified image of ``tests/assets/images.json`` (``--image`` for another),
recorded in the ledger. Inside it ``PROBE`` tries TCP connections to public
hosts on port 443, by IP and by name, with every tool the image has
(``python3``, ``bash`` with ``timeout``, ``curl``, ``wget``). The sandbox
is then ended with the stop cleanup of ``daytona_ops``.

Key mode. The WP-v3-7 gate record states the key's mode (since 2026-11-04
a key that deletes and lists), and the launch relies on it: ``count`` sees
the organization only through the listing, and kills are deletes. So the
check also asserts it on every run: a listing by the probe's own labels
(``d153_tool=egress`` and its ``d153_probe`` name) must find the probe
sandbox before its cleanup, and the cleanup must be ``deleted``; the
report's ``key_mode`` says what the key did. A key that lost delete or
list refuses the launch even though the stop cleanup still ends the
sandbox.

Fail closed. The launch may go on (exit 0) only when the probe ran with at
least one tool, every attempt failed, the sandbox was listed and deleted.
A connection that succeeded (exit 1), a probe that could not run or had no
tool, a create that failed, a key without delete or list, or a sandbox
left behind (exit 1 or 2) refuses it. Run it before ``daytona_reap.py
count``, so the count also sees a probe sandbox that was not ended.

The key is read only from the file named by ``D153_DAYTONA_KEY_FILE`` (or
``--key-file``); it is never printed. Run it with the harness venv (the
``daytona`` extra).

  python setup/daytona_egress.py [--image REF] [--report FILE]
"""

from __future__ import annotations

import argparse
import json
import re
import secrets
import shlex
import sys
import time
from collections.abc import Callable
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import daytona_ops  # noqa: E402
from daytona_ledger import CLOSED_OUTCOMES, DELETED, Ledger  # noqa: E402

TASK_ROOT = Path(__file__).resolve().parents[1]
IMAGES = TASK_ROOT / "tests" / "assets" / "images.json"
SHAPE = (4, 8, 10)
TTL_MINUTES = 15
CREATE_TIMEOUT = 900.0
EXEC_TIMEOUT = 180
LABELS = {"d153_tool": "egress"}
# Public hosts on 443, by IP (no DNS needed) and by name.
TARGETS = ("1.1.1.1:443", "8.8.8.8:443", "example.com:443", "pypi.org:443")
EXIT_BLOCKED, EXIT_OPEN, EXIT_NO_TOOL = 0, 10, 11

PROBE = r"""
open=0; tools=0
attempt() { if "$@" >/dev/null 2>&1; then echo "open $target $tool"; open=$((open+1)); else echo "blocked $target $tool"; fi; }
for target in __TARGETS__; do
  host=${target%:*}; port=${target#*:}
  if command -v python3 >/dev/null 2>&1; then tool=python3; tools=$((tools|1))
    attempt python3 -c 'import socket,sys; socket.create_connection((sys.argv[1], int(sys.argv[2])), timeout=6).close()' "$host" "$port"; fi
  if command -v bash >/dev/null 2>&1 && command -v timeout >/dev/null 2>&1; then tool=bash; tools=$((tools|2))
    attempt timeout 8 bash -c 'exec 3<>"/dev/tcp/$0/$1"' "$host" "$port"; fi
  if command -v curl >/dev/null 2>&1; then tool=curl; tools=$((tools|4))
    attempt curl -sS -o /dev/null --connect-timeout 6 --max-time 10 -k "https://$host:$port/"; fi
  if command -v wget >/dev/null 2>&1; then tool=wget; tools=$((tools|8))
    attempt wget -q -O /dev/null -T 6 -t 1 --no-check-certificate "https://$host:$port/"; fi
done
echo "summary tools=$tools open=$open"
if [ "$open" -gt 0 ]; then exit __OPEN__; fi
if [ "$tools" -eq 0 ]; then exit __NO_TOOL__; fi
exit __BLOCKED__
"""


class EgressError(RuntimeError):
    pass


def probe_script(targets: tuple[str, ...] = TARGETS) -> str:
    for target in targets:
        if not re.fullmatch(r"[A-Za-z0-9.-]+:[0-9]{1,5}", target):
            raise EgressError(f"refusing probe target {target!r}")
    return (PROBE.replace("__TARGETS__", " ".join(targets)).replace("__OPEN__", str(EXIT_OPEN))
            .replace("__NO_TOOL__", str(EXIT_NO_TOOL)).replace("__BLOCKED__", str(EXIT_BLOCKED)))


def default_image(images: Path = IMAGES) -> str:
    """The first SWE-bench Verified image (by instance id) of the pinned set,
    which the prewarm has cached before a launch."""
    pins = json.loads(images.read_text())
    swe = sorted(task for task, pin in pins.items() if pin.get("kind") == "swe" and pin.get("ref"))
    if not swe:
        raise EgressError(f"{images}: no pinned SWE-bench image")
    return pins[swe[0]]["ref"]


def parse(output: str) -> dict:
    lines = [line.split() for line in (output or "").splitlines()]
    attempts = [{"result": w[0], "target": w[1], "tool": w[2]} for w in lines
                if len(w) == 3 and w[0] in ("open", "blocked")]
    return {"attempts": attempts, "open": [a for a in attempts if a["result"] == "open"]}


def check(client, ledger: Ledger | None, image: str, *, sleep: Callable[[float], None] = time.sleep,
          create_timeout: float = CREATE_TIMEOUT, exec_timeout: int = EXEC_TIMEOUT) -> dict:
    """Create one Work shaped sandbox, probe its egress, end it; the report's
    ``ok`` is True only when every attempt failed and the sandbox is gone."""
    name = f"d153-egress-{secrets.token_hex(4)}"
    labels = {**LABELS, "d153_probe": name}
    report: dict = {"image": image, "name": name, "network": "network_block_all", "labels": labels, "ok": False}
    try:
        box = daytona_ops.create_tracked(client, ledger, name=name, image=image, shape=SHAPE, labels=labels,
                                         ttl_minutes=TTL_MINUTES, timeout=create_timeout, source="daytona_egress",
                                         sleep=sleep)
    except Exception as error:  # noqa: BLE001 (fail closed: no proof, no launch)
        report["error"] = f"create failed: {str(error)[:300]}"
        return report
    report["sandbox_id"] = box.id
    try:
        try:
            code, output = client.exec(box.id, "sh -c " + shlex.quote(probe_script()), timeout=exec_timeout)
        except Exception as error:  # noqa: BLE001
            report["error"] = f"probe failed: {str(error)[:300]}"
            code, output = None, ""
        report["exit_code"] = code
        report.update(parse(output))
        try:  # after the probe: a new sandbox can lag behind in the listing
            report["listed"], report["listings"], report["listed_after_sec"] = daytona_ops.listed_within(
                client, labels, box.id, sleep=sleep)
        except Exception as error:  # noqa: BLE001 (a refused listing is a key that cannot list)
            report["listed"] = False
            report["list_error"] = str(error)[:200]
    finally:
        report["cleanup"] = daytona_ops.cleanup(client, box, ledger, sleep=sleep, settle_timeout=create_timeout)
    if code == EXIT_OPEN or report.get("open"):
        report["verdict"] = "egress_open"
    elif code == EXIT_NO_TOOL:
        report["verdict"] = "no_probe_tool"
    elif code == EXIT_BLOCKED and report["attempts"]:
        report["verdict"] = "blocked"
    else:
        report["verdict"] = "inconclusive"
    report["key_mode"] = {"delete": report["cleanup"] == DELETED, "list": report["listed"]}
    report["ok"] = (report["verdict"] == "blocked" and report["cleanup"] in CLOSED_OUTCOMES
                    and report["key_mode"] == {"delete": True, "list": True})
    return report


def main(argv: list[str] | None = None, client=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--image", help="the probe sandbox's image (default: a pinned SWE-bench Verified image)")
    parser.add_argument("--ledger", type=Path)
    parser.add_argument("--report", type=Path)
    parser.add_argument("--key-file")
    parser.add_argument("--target", default=daytona_ops.DEFAULT_TARGET)
    parser.add_argument("--api-url")
    args = parser.parse_args(argv)
    try:
        ledger = Ledger(args.ledger) if args.ledger else Ledger.from_env()
        if ledger is None:
            raise EgressError("the egress check needs the ledger (D153_DAYTONA_LEDGER is off): a key that "
                              "cannot list finds a probe sandbox that was not ended only there")
        image = args.image or default_image()
        if client is None:
            client = daytona_ops.real_ops(args.key_file, args.target, args.api_url)
        report = check(client, ledger, image)
    except (EgressError, daytona_ops.OpsError, OSError, ValueError) as error:
        print(f"daytona_egress: {error}", file=sys.stderr)
        return 2
    if args.report:
        args.report.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
    print(json.dumps({k: report.get(k) for k in ("verdict", "cleanup", "key_mode", "ok")}
                     | {"open": len(report.get("open", ()))}, sort_keys=True))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
