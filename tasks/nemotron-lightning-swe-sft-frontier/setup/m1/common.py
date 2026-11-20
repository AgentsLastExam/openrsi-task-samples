"""Shared helpers of the M1 rig (standard library only).

Site values (accounts, partitions, paths, key file) come from the
environment or from an uncommitted site file (``site.env`` beside this
file, or ``D153_M1_SITE``); nothing site specific is hard coded.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
TASK_ROOT = HERE.parent.parent
PINS = json.loads((HERE / "pins.json").read_text())
KST = _dt.timezone(_dt.timedelta(hours=9), "KST")


def load_site(path: str | os.PathLike | None = None) -> dict[str, str]:
    """``KEY=VALUE`` lines of the site file, overridden by the environment."""
    values: dict[str, str] = {}
    candidate = path or os.environ.get("D153_M1_SITE") or (HERE / "site.env")
    candidate = Path(candidate)
    if candidate.is_file():
        for raw in candidate.read_text().splitlines():
            line = raw.split("#", 1)[0].strip() if not raw.lstrip().startswith("#") else ""
            if not line or "=" not in line:
                continue
            key, _, value = line.partition("=")
            values[key.strip()] = value.strip().strip('"').strip("'")
    for key, value in os.environ.items():
        if key.startswith("D153_M1_") or key == "RSI_E2B_KEY_FILE":
            values[key] = value
    return values


def require(site: dict[str, str], key: str) -> str:
    value = site.get(key, "")
    if not value or value.startswith("<"):
        raise SystemExit(f"site value {key} is not set (see setup/m1/site.env.example)")
    return value


def stamp() -> str:
    """UTC and KST, as every rig log line carries."""
    now = _dt.datetime.now(_dt.timezone.utc)
    return f"{now:%Y-%m-%dT%H:%M:%SZ} ({now.astimezone(KST):%H:%M:%S} KST)"


def log(message: str, *, stream=None) -> None:
    print(f"[m1 {stamp()}] {message}", file=stream or sys.stderr, flush=True)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: str | os.PathLike) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def write_json(path: str | os.PathLike, value, *, mode: int | None = None) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(value, indent=1, sort_keys=True) + "\n")
    if mode is not None:
        os.chmod(tmp, mode)
    os.replace(tmp, path)
    return path


def wait_for(check, timeout: float, interval: float = 0.5, what: str = "condition"):
    end = time.monotonic() + timeout
    while True:
        value = check()
        if value:
            return value
        if time.monotonic() > end:
            raise TimeoutError(f"timed out waiting for {what}")
        time.sleep(interval)


class Results:
    """Ordered named checks with evidence, written as JSON for the report."""

    def __init__(self, path: str | os.PathLike | None):
        self.path = Path(path) if path else None
        self.items: list[dict] = []

    def add(self, name: str, ok: bool | None, **evidence) -> bool | None:
        item = {"check": name, "ok": ok, "at": stamp(), **evidence}
        self.items.append(item)
        state = {True: "PASS", False: "FAIL", None: "INFO"}[ok]
        log(f"{state} {name} {json.dumps(evidence, sort_keys=True, default=str)[:600]}")
        self.flush()
        return ok

    def flush(self) -> None:
        if self.path is not None:
            write_json(self.path, {"checks": self.items})

    @property
    def failed(self) -> list[str]:
        return [item["check"] for item in self.items if item["ok"] is False]
