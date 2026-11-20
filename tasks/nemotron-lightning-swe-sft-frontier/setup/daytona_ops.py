#!/usr/bin/env python3
"""Daytona operations of the d153 operator tools (decision 2 of V3_PLAN.md):
a small synchronous client protocol, its adapter over the pinned SDK, a
tracked create and a cleanup that works with a key that may not delete.

The client protocol (the real ``SdkDaytonaOps`` and the tests' fakes):

    create(name, image, shape, *, labels, ttl_minutes, timeout) -> Box
    get(id_or_name) -> Box | None
    delete(sandbox_id)   raises Refused when the key may not delete, NotFound when it is gone
    stop(sandbox_id)     raises NotFound when it is gone
    list(labels) -> list[Box]   (empty for a key that cannot list)
    exec(sandbox_id, command, *, timeout) -> (exit_code, output)   (the egress check's probe)

``Box`` is (id, name, state, labels). Every sandbox these tools make is
ephemeral (auto delete interval 0), private, root, with all network blocked
and a TTL and auto stop of ``ttl_minutes``, so one whose owner died is
stopped and then deleted by Daytona itself.

The image of a create is ``Image.base(ref).entrypoint(["sleep", "infinity"])``,
the exact form of the bundled harness's Daytona backend
(``SdkDaytonaClient._image`` in ``RSI-Harness/src/rsi_harness/runtime/sandbox_daytona.py``,
checked by ``harness_image_form``), so a prewarm fills the same Daytona build
cache entry the broker's first pull uses.

Cleanup (``cleanup``; the AutoEnvScaling fork's ``cleanup_sandbox`` at
``b525da5``, synchronous): a delete first (``deleted``; ``gone`` when it no
longer existed); when Daytona refuses it (the key of 2026-10-30, VERIFIED
2026-10-30: 403; the key of 2026-11-04 deletes, MEASURED 2026-11-04), wait
while the sandbox still starts or builds, stop it,
then read it until Daytona answers not found (``stopped_and_gone``; an
ephemeral sandbox is deleted when it stops, VERIFIED 2026-10-30). One still
there about 30 s after its stop is ``leftover`` when its state shows it is
not running (only its TTL is left to remove it) and ``running_leftover``
otherwise. Every outcome goes to the ledger.

The key is read from the file named by ``D153_DAYTONA_KEY_FILE`` (or
``--key-file``); it is never printed, and error texts have it replaced.
"""

from __future__ import annotations

import ast
import dataclasses
import os
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from daytona_ledger import (CLOSED_OUTCOMES, DELETED, GONE, LEFTOVER, RUNNING_LEFTOVER, STOPPED_AND_GONE,
                            Ledger)

TASK_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = TASK_ROOT.parent
HARNESS_DAYTONA = REPO_ROOT / "RSI-Harness" / "src" / "rsi_harness" / "runtime" / "sandbox_daytona.py"
SDK_VERSION = "0.227.0"
KEY_FILE_ENV = "D153_DAYTONA_KEY_FILE"
DEFAULT_TARGET = "us"
DEFAULT_API_URL = "https://app.daytona.io/api"
# The organization's per sandbox ceiling, measured 2026-10-30 (VERIFIED):
# every larger request ran at 4 vCPU, 8 GiB and 10 GiB with no refusal.
CEILING = (4, 8, 10)
# Sandbox states that cannot be stopped yet (still starting or building).
SETTLING_STATES = frozenset({"creating", "restoring", "pending_build", "building_snapshot", "pulling_snapshot",
                             "starting", "resizing", "snapshotting"})
NOT_RUNNING_STATES = frozenset({"stopped", "archived", "archiving", "error", "build_failed", "destroyed",
                                "destroying"})
GONE_STATES = frozenset({"destroyed", "destroying"})
GONE_CHECK_PAUSES = (0.5, 1.0, 2.0, 4.0, 8.0, 15.0)
SETTLE_POLL_S = 5.0
STOP_ROUNDS = 3


class OpsError(RuntimeError):
    pass


class Refused(OpsError):
    """Daytona refused the call for this key (403)."""


class NotFound(OpsError):
    """Daytona does not know the sandbox (any more)."""


# HTTP statuses that prove Daytona processed a request and refused it, so a
# refused create made no sandbox. 408 (request timeout) is not one of them.
DEFINITE_STATUSES = frozenset(range(400, 500)) - {408}


def definite_refusal(error: BaseException) -> bool:
    """Whether a failed create certainly made no sandbox: Daytona answered it
    with a refusal (403, 404, any other 4xx but 408), or the SDK refused it
    before sending. A timeout, a connection error or a 5xx may have reached
    Daytona after the request went out, so it is not definite."""
    return isinstance(error, (Refused, NotFound)) or bool(getattr(error, "definite", False))


@dataclasses.dataclass
class Box:
    id: str
    name: str | None = None
    state: str = ""
    labels: dict[str, str] = dataclasses.field(default_factory=dict)


def clamp_check(shape: tuple[int, int, int], ceiling: tuple[int, int, int] = CEILING) -> None:
    """Refuse a shape above the organization's measured ceiling: Daytona would
    run it smaller without saying so (the silent clamp)."""
    if any(want > top for want, top in zip(shape, ceiling)):
        raise OpsError(f"shape {shape} (vCPU, GiB, GiB) exceeds the organization's per sandbox ceiling {ceiling}; "
                       "Daytona would clamp it silently")


def harness_image_form(path: Path = HARNESS_DAYTONA) -> str:
    """The source of the harness backend's ``_image`` body, to check that
    these tools build the same image form."""
    tree = ast.parse(path.read_text(), filename=str(path))
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "_image":
            return ast.unparse(node.body[-1])
    raise OpsError(f"{path}: no _image")


IMAGE_FORM = "return self._daytona.Image.base(image).entrypoint(['sleep', 'infinity'])"


def read_key(path: str | os.PathLike | None = None, env: Mapping[str, str] | None = None) -> str:
    env = os.environ if env is None else env
    where = str(path or env.get(KEY_FILE_ENV) or "")
    if not where:
        raise OpsError(f"no Daytona key file: set {KEY_FILE_ENV} or pass --key-file (a file holding only the key)")
    try:
        text = Path(where).read_text()
    except (OSError, UnicodeError) as error:
        raise OpsError(f"the Daytona key file {where} is unreadable ({type(error).__name__})") from None
    key = text.strip()
    if not key or any(c.isspace() for c in key):
        raise OpsError(f"the Daytona key file {where} holds no single key")
    return key


class SdkDaytonaOps:
    """The client protocol over the pinned SDK (``daytona==0.227.0``); the key,
    the API URL and the target are always passed, so no variable or ``.env``
    file changes them."""

    def __init__(self, api_key: str, *, target: str = DEFAULT_TARGET, api_url: str | None = None):
        import importlib.metadata

        import daytona

        installed = importlib.metadata.version("daytona")
        if installed != SDK_VERSION:
            raise OpsError(f"needs daytona=={SDK_VERSION} (found {installed}): the harness venv's daytona extra")
        self._sdk = daytona
        self._key = api_key
        self._client = daytona.Daytona(daytona.DaytonaConfig(api_key=api_key, api_url=api_url or DEFAULT_API_URL,
                                                             target=target))
        self._boxes: dict[str, Any] = {}

    def _hide(self, error: BaseException) -> str:
        return str(error).replace(self._key, "***")[:300]

    def _box(self, sandbox: Any) -> Box:
        self._boxes[sandbox.id] = sandbox
        state = getattr(sandbox, "state", "")
        return Box(sandbox.id, getattr(sandbox, "name", None), str(getattr(state, "value", state) or "").lower(),
                   dict(getattr(sandbox, "labels", None) or {}))

    def _map(self, error: BaseException) -> OpsError:
        if isinstance(error, self._sdk.DaytonaNotFoundError):
            return NotFound(self._hide(error))
        forbidden = tuple(getattr(self._sdk, n) for n in ("DaytonaForbiddenError", "DaytonaAuthenticationError")
                          if hasattr(self._sdk, n))
        if isinstance(error, forbidden):
            return Refused(self._hide(error))
        mapped = OpsError(f"daytona {type(error).__name__}: {self._hide(error)}")
        validation = getattr(self._sdk, "DaytonaValidationError", None)
        mapped.definite = (getattr(error, "status_code", None) in DEFINITE_STATUSES
                           or (validation is not None and isinstance(error, validation)))
        return mapped

    def create(self, name, image, shape, *, labels, ttl_minutes, timeout):
        sdk = self._sdk
        cpus, memory_gib, disk_gib = shape
        params = sdk.CreateSandboxFromImageParams(
            image=sdk.Image.base(image).entrypoint(["sleep", "infinity"]),
            resources=sdk.Resources(cpu=cpus, memory=memory_gib, disk=disk_gib), name=name, os_user="root",
            labels=dict(labels), public=False, ephemeral=True, ttl_minutes=ttl_minutes,
            auto_stop_interval=ttl_minutes, network_block_all=True)
        try:
            return self._box(self._client.create(params, timeout=timeout))
        except Exception as error:  # noqa: BLE001 (mapped, the key hidden)
            mapped = self._map(error)
            mapped.sandbox_id = getattr(error, "sandbox_id", None)  # a create that timed out after the request
            raise mapped from None

    def get(self, id_or_name):
        try:
            return self._box(self._client.get(id_or_name))
        except Exception as error:  # noqa: BLE001
            mapped = self._map(error)
            if isinstance(mapped, NotFound):
                return None
            raise mapped from None

    def _sandbox(self, sandbox_id):
        sandbox = self._boxes.get(sandbox_id)
        if sandbox is None:
            if self.get(sandbox_id) is None:
                raise NotFound(sandbox_id)
            sandbox = self._boxes[sandbox_id]
        return sandbox

    def delete(self, sandbox_id):
        try:
            self._sandbox(sandbox_id).delete(timeout=60)
        except OpsError:
            raise
        except Exception as error:  # noqa: BLE001
            raise self._map(error) from None

    def stop(self, sandbox_id):
        try:
            self._sandbox(sandbox_id).stop(timeout=60, force=True)
        except OpsError:
            raise
        except Exception as error:  # noqa: BLE001
            raise self._map(error) from None

    def exec(self, sandbox_id, command, *, timeout):
        try:
            response = self._sandbox(sandbox_id).process.exec(command, timeout=int(timeout))
        except OpsError:
            raise
        except Exception as error:  # noqa: BLE001
            raise self._map(error) from None
        return int(response.exit_code), str(response.result or "")

    def list(self, labels):
        try:
            return [self._box(s) for s in self._client.list(self._sdk.ListSandboxesQuery(labels=dict(labels)))]
        except Exception as error:  # noqa: BLE001
            mapped = self._map(error)
            if isinstance(mapped, Refused):
                return []
            raise mapped from None


def real_ops(key_file: str | None, target: str, api_url: str | None) -> SdkDaytonaOps:
    return SdkDaytonaOps(read_key(key_file), target=target, api_url=api_url)


# A new sandbox can be missing from a listing for a moment after its create
# returned (MEASURED 2026-11-04: a listing 0.2 s after a 1 s create came back
# empty; one after a 10 s create found it).
LISTING_LAG_S = 30.0


def listed_within(client, labels: Mapping[str, str], sandbox_id: str, *, bound: float | None = None,
                  sleep: Callable[[float], None] = time.sleep,
                  clock: Callable[[], float] = time.monotonic) -> tuple[bool, int, float]:
    """Whether a listing by ``labels`` shows ``sandbox_id`` within ``bound``
    seconds of pauses: (found, listings made, seconds). A refused listing
    raises."""
    bound = LISTING_LAG_S if bound is None else bound
    began, tries, pause, waited = clock(), 0, 1.0, 0.0
    while True:
        tries += 1
        if sandbox_id in [box.id for box in client.list(labels)]:
            return True, tries, round(clock() - began, 2)
        if waited + pause > bound:
            return False, tries, round(clock() - began, 2)
        sleep(pause)
        waited += pause
        pause = min(pause * 2, 8.0)


def create_tracked(client, ledger: Ledger | None, *, name: str, image: str, shape: tuple[int, int, int],
                   labels: Mapping[str, str], ttl_minutes: int, timeout: float, source: str,
                   sleep: Callable[[float], None] = time.sleep) -> Box:
    """A create recorded in the ledger before the request (by its unique name)
    and after it (with the id). A create that fails after the request went
    out cleans up the sandbox it may have left (by the id the error carries,
    else by name) before the error propagates. When neither finds one, the
    entry is closed as gone only on a definite refusal (``definite_refusal``);
    after a timeout, a connection error or a 5xx it stays open without an id,
    so ``daytona_reap.py count`` reports it unconfirmed until a later get by
    name settles it or ``PENDING_GRACE_S`` passes (the sandbox may still be
    on its way, and get by name was not measured with the current key)."""
    clamp_check(shape)
    if ledger is not None:
        ledger.record_create(name=name, labels=labels, ttl_minutes=ttl_minutes, source=source)
    try:
        box = client.create(name, image, shape, labels=labels, ttl_minutes=ttl_minutes, timeout=timeout)
    except Exception as error:
        left = None
        for key in (getattr(error, "sandbox_id", None), name):
            if key:
                try:
                    left = client.get(key)
                except OpsError:
                    left = None
                if left is not None:
                    break
        if left is not None:
            if ledger is not None:
                ledger.record_create(name=name, labels=labels, sandbox_id=left.id, ttl_minutes=ttl_minutes,
                                     source=source)
            cleanup(client, left, ledger, sleep=sleep, settle_timeout=timeout)
        elif ledger is not None and definite_refusal(error):
            ledger.record_end(None, GONE, name=name, detail=f"create refused: {str(error)[:200]}")
        raise
    if ledger is not None:
        ledger.record_create(name=name, labels=labels, sandbox_id=box.id, ttl_minutes=ttl_minutes, source=source)
    return box


def cleanup(client, box: Box, ledger: Ledger | None, *, sleep: Callable[[float], None] = time.sleep,
            settle_timeout: float = 900.0) -> str:
    """End a sandbox (see the module docstring) and record the outcome."""
    outcome, detail = _cleanup(client, box, sleep=sleep, settle_timeout=settle_timeout)
    if ledger is not None:
        ledger.record_end(box.id, outcome, name=box.name, detail=detail)
    return outcome


def _refresh(client, box: Box) -> bool | None:
    """True when the sandbox still exists (its state refreshed), False when it
    is gone, None when it could not be read."""
    try:
        found = client.get(box.id)
    except OpsError:
        return None
    if found is None or found.state in GONE_STATES:
        return False
    box.state = found.state
    return True


def _cleanup(client, box: Box, *, sleep, settle_timeout) -> tuple[str, str]:
    if box.state in GONE_STATES:
        return GONE, ""
    try:
        client.delete(box.id)
        return DELETED, ""
    except NotFound:
        return GONE, ""
    except Refused:
        pass  # a key without delete:sandboxes: stop, then prove it gone

    def settle() -> bool:
        waited = 0.0
        while box.state in SETTLING_STATES and waited < settle_timeout:
            sleep(SETTLE_POLL_S)
            waited += SETTLE_POLL_S
            if _refresh(client, box) is False:
                return False
        return True

    detail = ""
    if box.state in SETTLING_STATES and not settle():
        return GONE, ""
    for n in range(STOP_ROUNDS):
        try:
            client.stop(box.id)
            break
        except NotFound:
            return STOPPED_AND_GONE, detail
        except OpsError as error:
            detail = f"stop failed: {str(error)[:200]}"
        present = _refresh(client, box)
        if present is False:
            return STOPPED_AND_GONE, detail
        if box.state in SETTLING_STATES and not settle():
            return STOPPED_AND_GONE, detail
        if present is None or box.state not in ({"started"} | SETTLING_STATES):
            break
        if n < STOP_ROUNDS - 1:
            sleep(2.0 ** n)
    present: bool | None = None
    for pause in (*GONE_CHECK_PAUSES, None):
        present = _refresh(client, box)
        if present is False:
            return STOPPED_AND_GONE, detail
        if pause is not None:
            sleep(pause)
    if present is None:
        detail = "; ".join(x for x in (detail, "could not read it after the stop") if x)
    return (LEFTOVER if box.state in NOT_RUNNING_STATES else RUNNING_LEFTOVER), detail


__all__ = ["CEILING", "CLOSED_OUTCOMES", "IMAGE_FORM", "LISTING_LAG_S", "Box", "NotFound", "OpsError", "Refused",
           "SdkDaytonaOps", "cleanup", "clamp_check", "create_tracked", "definite_refusal", "harness_image_form",
           "listed_within", "read_key", "real_ops"]
