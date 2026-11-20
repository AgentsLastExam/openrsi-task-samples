#!/usr/bin/env python3
"""Work client of the environment route (standard library only).

The environment route is an operator service outside Work. It runs the
AutoEnvScaling proposer (GPT-6.1 Sol, ``gpt-6.1-sol``, in Codex 0.162.1 at
reasoning effort xhigh with the AutoEnvScaling skill; its model calls go
through a ChatGPT login on the operator's gateway) in Daytona sandboxes of a
sandbox account of its own, admits what the proposer writes, builds each
admitted environment's image and returns the environment with a signed
receipt. Work reaches it only through the egress gateway (``/envroute``), with
the gateway URL and token of ``egress.py`` (D153_GATEWAY_URL,
D153_GATEWAY_TOKEN).

Requests are structured, never free text: the route refuses any other field,
so your own words never become task text, and it takes no rollouts and no
other feedback from you. The proposer works from the parent environment and
the direction alone (no pass rate, no failure summary, no call to your
policy).

Commands:

    envroute.py status
        the model, the route's budget left (chains, episodes, tokens; on the
        operator's backup API key also USD), whether the proposer's login
        serves now, the chains by state, the route's limits (16 live
        sandboxes, 12 during a Judge round, revisions per chain) and the
        sandboxes it holds
    envroute.py generate --assignment FILE
        start one chain. FILE is a JSON object with exactly two keys:
        {"parent": "<environment id>", "direction": "harder"} or "simpler".
        The parent is an environment this route admitted (from generate or
        build). Prints the chain record, whose id ("chn-...") the commands
        below take
    envroute.py revise CHAIN --direction harder|simpler
        ask a finished chain for a revision of its environment (up to 2
        revisions per chain, the route's own revisions after a refused
        admission included)
    envroute.py wait CHAIN [--timeout S]
        wait until the chain is admitted, refused or failed (default 3 h,
        in long polls of at most 50 s); prints the chain record with each
        revision's admission report
    envroute.py fetch ID --out DIR
        ID is an environment id ("env-...") or a chain id (its latest
        admitted environment). Downloads the task tree, checks the archive,
        the tree and the report against the route's signed receipt, writes
        the task to DIR, keeps the task tree, report and receipt under
        /workspace/research/environments/<id>/ (the route's receipts, signed
        with the route's key, stay apart from the gateway's receipts in
        /workspace/research/receipts/), and prints the line
        for /workspace/candidate/environments.jsonl (id, source, receipts,
        task tree sha256, image pin, task_generators, report sha256)
    envroute.py build --receipt ID [--task NAME]
        admit public task data you fetched with ``egress.py fetch``: ID is
        that file's receipt. The route fetches the receipted file itself at
        the receipt's pinned revision, checks its digest, assembles the
        Harbor task with its pinned converter for that source (a source
        without one is refused) and runs the same admission without a
        proposer; you never write the task's files. For an archive that
        holds many tasks (a Tmax ``tasks.zip``, for example) NAME is the
        directory name of one task in it; the route refuses a name the
        archive does not have
    envroute.py pubkey
        the route's receipt public key and key id
    envroute.py verify
        check every kept environment receipt and its tree again

What admission is (the route's report lists each check): AutoEnvScaling's
validation (the image builds, the reference solution scores 1, an empty
solution scores below 0.5, the rubric review of ``harbor check``), the
canary step, the 13 word rule against Terminal-Bench 2.1 and SWE-bench
Verified, the d153 screens, the image build and the image gate, then the
reference and empty runs again with network none on that pinned image, so
the image the receipt pins is the image these runs checked. A report never
shows held out text; it says which check failed, with rewards, rubric
criteria, files and screen rules. The image pin in the receipt is the only
way to run the environment in your sandboxes. The receipt's ``task_sha256``
is the sha256 over the lines ``[relative path, "x" or "-", sha256]``
(compact JSON, one per file, in pathlib order: paths compared component by
component, so ``a/b`` comes before ``a-b``) of the task tree, which
``verify`` recomputes.

The same functions are importable (EnvRoute, generate, revise, wait, fetch,
build, status) for Work scripts.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import shutil
import sys
import tarfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from egress import EgressError, Gateway, atomic_write, verify_signature  # noqa: E402

DIRECTIONS = ("harder", "simpler")
ENV_ID = re.compile(r"^env-[0-9]{10}-[0-9a-f]{12}$")
CHAIN_ID = re.compile(r"^chn-[0-9]{10}-[0-9a-f]{12}$")
RECEIPT_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{7,127}$")
TASK_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
PATH_PART = re.compile(r"^[A-Za-z0-9._+@=,~-][A-Za-z0-9 ._+@=,~-]{0,254}$")
REQUESTS = {"generate": ({"parent", "direction"}, set()), "revise": ({"direction"}, set()),
            "build": ({"receipt"}, {"task"})}
PATTERNS = {"parent": ENV_ID, "direction": re.compile(r"^(?:harder|simpler)$"), "receipt": RECEIPT_ID,
            "task": TASK_NAME}
TERMINAL = ("admitted", "refused", "failed")
POLL_WAIT = 50
MAX_FILES = 20000
MAX_BYTES = 1 << 30


class RouteError(EgressError):
    pass


def check_request(kind, obj):
    """The request with exactly its keys and value forms (the route and the gateway refuse anything else)."""
    required, optional = REQUESTS[kind]
    if not isinstance(obj, dict) or not required <= set(obj) or set(obj) - required - optional:
        raise RouteError(f"a {kind} request has exactly the keys {sorted(required | optional)}")
    for key, value in obj.items():
        if not isinstance(value, str) or not PATTERNS[key].fullmatch(value):
            raise RouteError(f"{key} has the wrong form")
    return {k: obj[k] for k in sorted(obj)}


def tree_sha256(root):
    """The receipt's task_sha256 of a task tree (regular files only)."""
    root = Path(root)
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            raise RouteError(f"{path.relative_to(root)} is a link; a task tree holds regular files only")
        if not path.is_file():
            continue
        entry = [path.relative_to(root).as_posix(), "x" if path.stat().st_mode & 0o111 else "-",
                 hashlib.sha256(path.read_bytes()).hexdigest()]
        digest.update((json.dumps(entry, separators=(",", ":")) + "\n").encode())
    return digest.hexdigest()


def unpack(data, dest):
    dest = Path(dest)
    if dest.exists():
        raise RouteError(f"{dest} exists already; choose a new directory")
    dest.mkdir(parents=True)
    count = total = 0
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        for member in tar.getmembers():
            parts = member.name.split("/")
            if not member.isfile() or any(p in ("", ".", "..") or not PATH_PART.fullmatch(p) for p in parts):
                raise RouteError("the archive holds an entry that is not a plain file")
            count += 1
            total += member.size
            if count > MAX_FILES or total > MAX_BYTES:
                raise RouteError("the archive is larger than a task tree may be")
            target = dest.joinpath(*parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            with tar.extractfile(member) as source, open(target, "wb") as stream:
                shutil.copyfileobj(source, stream)
            os.chmod(target, 0o755 if member.mode & 0o111 else 0o644)
    return dest


class EnvRoute:
    """The route through the gateway; gw is an egress.Gateway (url and token from the environment)."""

    def __init__(self, gw=None, pubkey=None):
        self.gw = gw or Gateway()
        self._pubkey = bytes.fromhex(pubkey) if pubkey else None

    def call(self, method, path, body=None, ok=(200,), timeout=None):
        data = None if body is None else json.dumps(body, sort_keys=True, separators=(",", ":")).encode()
        headers = {"Content-Type": "application/json"} if data is not None else {}
        status, _, raw = self.gw.request(method, "/envroute/" + path, data, headers, timeout=timeout, ok=ok)
        return status, raw

    def json(self, method, path, body=None, ok=(200, 202), timeout=None):
        return json.loads(self.call(method, path, body, ok, timeout)[1])

    def public_key(self):
        if self._pubkey is None:
            pinned = os.environ.get("D153_ENVROUTE_PUBKEY", "").strip()
            key = bytes.fromhex(self.json("GET", "pubkey")["public_key"])
            if pinned and bytes.fromhex(pinned) != key:
                raise RouteError("the route's key differs from D153_ENVROUTE_PUBKEY")
            self._pubkey = key
        return self._pubkey

    def check_receipt(self, receipt):
        if receipt.get("kind") != "environment" or not verify_signature(receipt, self.public_key()):
            raise RouteError("the environment receipt does not verify")
        if not ENV_ID.fullmatch(str(receipt.get("id"))):
            raise RouteError("malformed environment id")
        return receipt


def status(route):
    return route.json("GET", "status")


def generate(route, assignment):
    return route.json("POST", "generate", check_request("generate", assignment))


def revise(route, chain, direction):
    if not CHAIN_ID.fullmatch(chain):
        raise RouteError("a chain id looks like chn-<digits>-<hex>")
    return route.json("POST", f"chains/{chain}/revise", check_request("revise", {"direction": direction}))


def build(route, receipt, task=None):
    request = {"receipt": receipt, **({"task": task} if task is not None else {})}
    return route.json("POST", "build", check_request("build", request))


def wait(route, chain, timeout=10800):
    if not CHAIN_ID.fullmatch(chain):
        raise RouteError("a chain id looks like chn-<digits>-<hex>")
    deadline = time.time() + timeout
    while True:
        record = route.json("GET", f"chains/{chain}?wait={POLL_WAIT}", timeout=POLL_WAIT + 60)
        if record["status"] in TERMINAL or time.time() >= deadline:
            return record


def latest_environment(route, ident):
    if ENV_ID.fullmatch(ident):
        return ident
    if CHAIN_ID.fullmatch(ident):
        record = route.json("GET", f"chains/{ident}")
        if not record["environments"]:
            raise RouteError(f"the chain has no admitted environment (status {record['status']})")
        return record["environments"][-1]
    raise RouteError("ID is an environment id (env-...) or a chain id (chn-...)")


def manifest_line(receipt):
    """The environments.jsonl line of an admitted environment."""
    return {"id": receipt["id"], "source": receipt["source"], "receipts": [receipt["id"]] + (
        [receipt["source_receipt"]["id"]] if isinstance(receipt.get("source_receipt"), dict) else []),
        "task_sha256": receipt["task_sha256"], "image": receipt["image"]["pin"],
        "task_generators": receipt.get("task_generators", []), "report_sha256": receipt["report_sha256"]}


def fetch(route, ident, out):
    env_id = latest_environment(route, ident)
    raw_receipt = route.call("GET", f"environments/{env_id}/receipt.json")[1]
    receipt = route.check_receipt(json.loads(raw_receipt))
    if receipt["id"] != env_id:
        raise RouteError("the receipt names another environment")
    archive = route.call("GET", f"environments/{env_id}/task.tar.gz", timeout=1800)[1]
    if hashlib.sha256(archive).hexdigest() != receipt["archive_sha256"]:
        raise RouteError("the archive differs from its receipt")
    report = route.call("GET", f"environments/{env_id}/report.json")[1]
    if hashlib.sha256(report).hexdigest() != receipt["report_sha256"]:
        raise RouteError("the admission report differs from its receipt")
    keep = route.gw.research / "environments" / env_id
    staging = keep.with_name(f".{env_id}.{os.getpid()}.partial")
    if staging.exists():
        shutil.rmtree(staging)
    unpack(archive, staging / "task")
    if tree_sha256(staging / "task") != receipt["task_sha256"]:
        shutil.rmtree(staging)
        raise RouteError("the task tree differs from its receipt")
    atomic_write(staging / "report.json", report)
    atomic_write(staging / "receipt.json", raw_receipt)
    if keep.exists():
        shutil.rmtree(keep)
    os.replace(staging, keep)
    out = Path(out)
    unpack(archive, out)
    return {"environment": env_id, "task_dir": str(out), "kept": str(keep), "image": receipt["image"]["pin"],
            "environments_jsonl": manifest_line(receipt)}


def verify(route):
    problems = []
    checked = 0
    root = route.gw.research / "environments"
    for home in sorted(root.glob("env-*")) if root.is_dir() else []:
        checked += 1
        try:
            receipt = route.check_receipt(json.loads((home / "receipt.json").read_bytes()))
            if receipt["id"] != home.name:
                raise RouteError("the receipt names another environment")
            if tree_sha256(home / "task") != receipt["task_sha256"]:
                raise RouteError("the task tree differs from its receipt")
            if hashlib.sha256((home / "report.json").read_bytes()).hexdigest() != receipt["report_sha256"]:
                raise RouteError("the report differs from its receipt")
        except (OSError, ValueError, KeyError, EgressError) as exc:
            problems.append({"environment": home.name, "problem": str(exc)})
    return {"checked": checked, "problems": problems}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--url")
    parser.add_argument("--cafile")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("status")
    sub.add_parser("pubkey")
    sub.add_parser("verify")
    p = sub.add_parser("generate")
    p.add_argument("--assignment", required=True, help="JSON file: {\"parent\": ENV_ID, \"direction\": \"harder\"|\"simpler\"}")
    p = sub.add_parser("revise")
    p.add_argument("chain")
    p.add_argument("--direction", required=True, choices=DIRECTIONS)
    p = sub.add_parser("wait")
    p.add_argument("chain")
    p.add_argument("--timeout", type=float, default=10800)
    p = sub.add_parser("fetch")
    p.add_argument("id")
    p.add_argument("--out", required=True)
    p = sub.add_parser("build")
    p.add_argument("--receipt", required=True)
    p.add_argument("--task")
    args = parser.parse_args(argv)
    try:
        route = EnvRoute(Gateway(args.url, cafile=args.cafile))
        if args.command == "status":
            out = status(route)
        elif args.command == "pubkey":
            key = route.public_key()
            out = {"public_key": key.hex(), "key_id": hashlib.sha256(key).hexdigest()[:16]}
        elif args.command == "verify":
            out = verify(route)
        elif args.command == "generate":
            try:
                assignment = json.loads(Path(args.assignment).read_text())
            except (OSError, ValueError) as exc:
                raise RouteError(f"cannot read the assignment file ({type(exc).__name__})") from None
            out = generate(route, assignment)
        elif args.command == "revise":
            out = revise(route, args.chain, args.direction)
        elif args.command == "wait":
            out = wait(route, args.chain, args.timeout)
        elif args.command == "fetch":
            out = fetch(route, args.id, args.out)
        else:
            out = build(route, args.receipt, args.task)
        print(json.dumps(out, indent=1, sort_keys=True))
        if args.command == "verify" and out["problems"]:
            return 1
    except EgressError as exc:
        print("envroute: " + str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
