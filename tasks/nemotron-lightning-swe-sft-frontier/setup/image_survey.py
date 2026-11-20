#!/usr/bin/env python3
"""Surveys of the pinned task images from registry reads only (WP-v3-7 of
V3_PLAN.md): no pull, no sandbox, no credential.

``users``: for every pin of ``tests/assets/images.json`` that has a ref (all
589), read the linux/amd64 manifest by its pinned ``amd64_digest`` (the body
must hash to it) and then its config blob (the body must hash to the
manifest's config digest), anonymously, from the pin's own registry
(``mirror.gcr.io``; ``ghcr.io`` for the 2 derived images). Each row records
the config's ``User``, ``os`` and ``architecture`` and the history lines that
set a user. The bundled remote backends (RSI-Harness ``ede1e7c``, since ``b30cbe3``,
``sandbox_remote.py``) use an image's configured ``User`` only when the env
spec names none, and refuse a ``user:group`` one; the d153 specs name
``root``, so a ``user:group`` image would matter only without that, and this
survey makes the absence repeatable. A read is retried (``--tries``):
``mirror.gcr.io`` answered one pinned config blob with a 404 on 2026-11-04
that passed on the retry.

  python setup/image_survey.py users [--images tests/assets/images.json] [--report FILE]
                                     [--concurrency 12] [--tries 4] [--only TASK ...]

Exit status: 0 every image read, linux/amd64, and no ``User`` holds ``:``;
1 a ``User`` with ``:`` or another platform; 2 a read still failing after
its tries, or bad input. The report feeds ``setup/gen_pins.py --users``,
which records each ``User`` in ``setup/image-users.json`` (outside
``tests/assets/images.json``, whose bytes stay as they are).
"""

from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import json
import re
import sys
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from threading import local as thread_local

sys.path.insert(0, str(Path(__file__).resolve().parent))

import qemu_derive  # noqa: E402

TASK_ROOT = Path(__file__).resolve().parents[1]
IMAGES = TASK_ROOT / "tests" / "assets" / "images.json"
FORMAT = 1
RETRY_PAUSES = (1.0, 2.0, 4.0, 8.0)
USER_LINE = re.compile(r"\bUSER\b")


class SurveyError(RuntimeError):
    pass


def registry_for(host: str) -> qemu_derive.Registry:
    """An anonymous reader of ``host`` (plain HTTP only for a loopback test registry)."""
    return qemu_derive.Registry(host, plain_http=bool(qemu_derive.LOOPBACK.match(host)), timeout=120.0)


def read_config(registry: qemu_derive.Registry, repository: str, amd64_digest: str) -> tuple[str, dict]:
    """(config digest, config document) of a manifest pinned by digest, both bodies checked."""
    manifest, _media = registry.manifest(repository, amd64_digest)  # checks the body against the digest
    config_digest = json.loads(manifest)["config"]["digest"]
    status, _headers, data = registry.request("GET", f"/v2/{repository}/blobs/{config_digest}",
                                              scopes=(f"repository:{repository}:pull",))
    if status != 200:
        raise registry.error(f"config blob {repository}@{config_digest}", status, data)
    if "sha256:" + hashlib.sha256(data).hexdigest() != config_digest:
        raise SurveyError(f"config blob {repository}@{config_digest}: body does not hash to its digest")
    return config_digest, json.loads(data)


def user_row(task: str, pin: dict, registry: qemu_derive.Registry, *, tries: int = 4,
             sleep: Callable[[float], None] = time.sleep) -> dict:
    ref, digest = pin.get("ref"), pin.get("amd64_digest")
    row = {"task": task, "ref": ref, "amd64_digest": digest, "kind": pin.get("kind")}
    try:
        _host, repository, _reference = qemu_derive.parse_ref(str(ref))
    except qemu_derive.DeriveError as error:
        return row | {"error": str(error), "tries": 0}
    errors: list[str] = []
    for attempt in range(1, max(1, tries) + 1):
        try:
            config_digest, document = read_config(registry, repository, str(digest))
        except (qemu_derive.RegistryError, qemu_derive.DeriveError, SurveyError, OSError, ValueError,
                KeyError, TypeError) as error:
            errors.append(f"{type(error).__name__}: {str(error)[:200]}")
            if attempt < tries:
                sleep(RETRY_PAUSES[min(attempt - 1, len(RETRY_PAUSES) - 1)])
            continue
        config = document.get("config") or {}
        history = [str(h.get("created_by") or "") for h in document.get("history") or () if isinstance(h, dict)]
        return row | {
            "config_digest": config_digest,
            "user": str(config.get("User") or ""),
            "os": document.get("os"),
            "architecture": document.get("architecture"),
            "user_history": [line[:200] for line in history if USER_LINE.search(line)],
            "tries": attempt,
            "retried_errors": errors,
        }
    return row | {"error": errors[-1] if errors else "no read", "tries": tries, "retried_errors": errors}


def survey_users(images: dict, *, concurrency: int = 12, tries: int = 4,
                 registry: Callable[[str], qemu_derive.Registry] = registry_for,
                 sleep: Callable[[float], None] = time.sleep) -> dict:
    if not 1 <= concurrency <= 64:
        raise SurveyError("--concurrency must be 1 to 64")
    pins = {task: pin for task, pin in images.items() if isinstance(pin, dict) and pin.get("ref")}
    local = thread_local()

    def one(task: str) -> dict:
        host = qemu_derive.parse_ref(str(pins[task]["ref"]))[0] if pins[task].get("ref") else ""
        readers = getattr(local, "readers", None)
        if readers is None:
            readers = local.readers = {}
        if host not in readers:
            readers[host] = registry(host)
        return user_row(task, pins[task], readers[host], tries=tries, sleep=sleep)

    with concurrent.futures.ThreadPoolExecutor(max_workers=concurrency) as pool:
        rows = list(pool.map(one, sorted(pins)))
    errors = [r for r in rows if r.get("error")]
    colon = [r["task"] for r in rows if ":" in str(r.get("user", ""))]
    platform = [r["task"] for r in rows
                if not r.get("error") and (r.get("os"), r.get("architecture")) != ("linux", "amd64")]
    users: dict[str, int] = {}
    for r in rows:
        if not r.get("error"):
            users[r["user"]] = users.get(r["user"], 0) + 1
    return {
        "format": FORMAT, "survey": "users",
        "measured_utc": datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "images": len(rows), "errors": len(errors), "retried": sum(1 for r in rows if r.get("retried_errors")),
        "users": dict(sorted(users.items())), "colon_users": colon, "not_linux_amd64": platform,
        "skipped_without_ref": sorted(set(images) - set(pins)), "rows": rows,
        "ok": not errors and not colon and not platform and len(pins) == len(images),
    }


def main(argv: list[str] | None = None,
         registry: Callable[[str], qemu_derive.Registry] = registry_for) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("survey", choices=("users",))
    parser.add_argument("--images", type=Path, default=IMAGES)
    parser.add_argument("--report", type=Path)
    parser.add_argument("--concurrency", type=int, default=12)
    parser.add_argument("--tries", type=int, default=4)
    parser.add_argument("--only", action="append", default=[], help="survey only this task; repeatable")
    args = parser.parse_args(argv)
    try:
        images = json.loads(args.images.read_text())
        if args.only:
            unknown = sorted(set(args.only) - set(images))
            if unknown:
                raise SurveyError(f"unknown tasks {unknown[:5]}")
            images = {t: images[t] for t in args.only}
        if args.tries < 1:
            raise SurveyError("--tries must be at least 1")
        report = survey_users(images, concurrency=args.concurrency, tries=args.tries, registry=registry)
    except (OSError, ValueError, SurveyError) as error:
        print(f"image_survey: {error}", file=sys.stderr)
        return 2
    if args.report:
        args.report.write_text(json.dumps(report, indent=1, sort_keys=True) + "\n")
    print(json.dumps({k: report[k] for k in ("images", "errors", "retried", "users", "colon_users",
                                             "not_linux_amd64", "ok")}, sort_keys=True))
    if report["errors"] or report["skipped_without_ref"]:
        return 2
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
