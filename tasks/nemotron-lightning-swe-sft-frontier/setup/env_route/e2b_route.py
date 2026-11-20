"""The route's E2B glue (``sandbox_provider = "e2b"``): one key per team, run tags, ledgers, restart cleanup.

AutoEnvScaling's E2B backend (``sandbox/e2b_backend.py`` at 720d5d9) and its
Harbor environment (``sandbox/harbor_e2b.py``) read ``E2B_API_KEY`` from the
process environment and tag sandboxes ``aes_owner`` only: no run id and no
ledger (the Daytona backend has both). The route runs two teams from one
process (any key of an E2B team can reach every sandbox of that team, as on
Daytona), so this module, without changing the fork:

* ``KeyedE2B`` stands in for the ``e2b`` module (the backend's ``e2b_module``
  argument): every class level SDK call gets the team's ``api_key`` and every
  sandbox it creates gets the route's tags (``d153_run``, ``d153_role`` and the
  operator's extra ``e2b.metadata``) and a line in that team's ledger;
* ``install_admission_tags`` swaps ``e2b.AsyncSandbox`` for such a stand-in
  without a key (the process key is the admission team's), so the trials
  Harbor starts on the operator host carry the tags and reach the admission
  ledger too;
* ``E2BReaper`` is the restart cleanup over both ledgers: it kills, with each
  team's key, every sandbox of the run the ledger names or the team lists
  under the run's tags, then lists again; what is still there, or could not
  be killed, is reported unconfirmed.

Not covered: the child trials the proposer's ``aes-validate`` tool starts
from inside its sandbox (the fork tags them ``aes_owner`` only, in the
proposer team). The route keeps each running episode's child reserve counted
for ``limits.restart_hold_s`` after a restart (service.py), and those trials
end by their own E2B lifetime (``on_timeout = "kill"``).
"""
from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path

RUN_KEY = "d153_run"
ROLE_KEY = "d153_role"
ROLES = ("admission", "proposer")
# Class level calls of AsyncSandbox and AsyncTemplate that take the connection options (api_key=...).
KEYED_CALLS = frozenset({"create", "connect", "kill", "list", "get_info", "set_timeout", "pause", "resume",
                         "build", "build_in_background", "exists", "alias_exists", "get_build_status", "delete"})


class Ledger:
    """One JSON line per created sandbox (``created``) and per confirmed end (``ended``), per team."""

    def __init__(self, path):
        self.path = Path(path)

    def add(self, event, sandbox_id, **fields):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps({"ts": round(time.time(), 3), "event": event, "sandbox_id": str(sandbox_id), **fields},
                          sort_keys=True)
        with open(self.path, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
            fh.flush()
            os.fsync(fh.fileno())

    def open_ids(self, run_id=None):
        """Sandbox ids created (by ``run_id`` when given) and not yet recorded as ended, in creation order."""
        created, ended = [], set()
        if not self.path.is_file():
            return []
        for line in self.path.read_text(encoding="utf-8").splitlines():
            try:
                rec = json.loads(line)
            except ValueError:
                continue  # a torn last line of a killed process
            sid = rec.get("sandbox_id")
            if rec.get("event") == "created" and (run_id is None or rec.get("run") == run_id) and sid not in created:
                created.append(sid)
            elif rec.get("event") == "ended":
                ended.add(sid)
        return [sid for sid in created if sid not in ended]


def tags(run_id, role, extra=None):
    out = {str(k): str(v) for k, v in (extra or {}).items()}
    out.update({RUN_KEY: run_id, ROLE_KEY: role})
    return out


class _KeyedClass:
    """An SDK class (AsyncSandbox, AsyncTemplate) whose class level calls carry one team's key and, for
    ``create``, the route's tags and a ledger line."""

    def __init__(self, cls, api_key, tag_values=None, ledger=None):
        self._cls, self._api_key, self._tags, self._ledger = cls, api_key, tag_values, ledger

    def __getattr__(self, name):
        attr = getattr(self._cls, name)
        if name not in KEYED_CALLS or not callable(attr):
            return attr
        if name == "create" and self._tags is not None:
            return self._create
        if self._api_key is None:
            return attr

        def call(*args, **kwargs):
            kwargs.setdefault("api_key", self._api_key)
            return attr(*args, **kwargs)
        return call

    async def _create(self, *args, metadata=None, **kwargs):
        if self._api_key is not None:
            kwargs.setdefault("api_key", self._api_key)
        merged = dict(metadata or {})
        merged.update(self._tags)
        sandbox = await self._cls.create(*args, metadata=merged, **kwargs)
        if self._ledger is not None:
            self._ledger.add("created", sandbox.sandbox_id, run=self._tags.get(RUN_KEY), role=self._tags.get(ROLE_KEY))
        return sandbox

    def __call__(self, *args, **kwargs):  # Template() and the like
        return self._cls(*args, **kwargs)


class KeyedE2B:
    """Stands in for the ``e2b`` module: one team's key on every class level call, the route's tags and ledger
    on every sandbox created through it."""

    def __init__(self, module, api_key, *, run_id, role, ledger, extra_tags=None):
        if role not in ROLES:
            raise ValueError(f"role is one of {ROLES}")
        self._module = module
        # The SDK's own class, also when install_admission_tags has swapped the module's.
        cls = getattr(module.AsyncSandbox, "_cls", module.AsyncSandbox)
        self.AsyncSandbox = _KeyedClass(cls, api_key, tags(run_id, role, extra_tags), ledger)
        self.AsyncTemplate = _KeyedClass(module.AsyncTemplate, api_key)

    def __getattr__(self, name):
        return getattr(self._module, name)


def install_admission_tags(module, *, run_id, ledger, extra_tags=None):
    """Tag (and record in the admission ledger) every sandbox this process creates through ``module.AsyncSandbox``
    with the process key: Harbor's E2B trials, the validation, the offline trials and an E2B image builder."""
    current = module.AsyncSandbox
    if isinstance(current, _KeyedClass):
        return current
    module.AsyncSandbox = _KeyedClass(current, None, tags(run_id, "admission", extra_tags), ledger)
    return module.AsyncSandbox


async def list_tagged(module, api_key, run_id, role=None):
    """Running or paused sandboxes of the team (key ``api_key``) tagged with ``run_id`` (and ``role`` when given)."""
    cls = getattr(module.AsyncSandbox, "_cls", module.AsyncSandbox)
    metadata = {RUN_KEY: run_id, **({ROLE_KEY: role} if role else {})}
    query = module.SandboxQuery(metadata=metadata, state=[module.SandboxState.RUNNING, module.SandboxState.PAUSED])
    paginator = cls.list(query=query, api_key=api_key)
    found = []
    while paginator.has_next:
        found += list(await paginator.next_items())
    return found


class E2BReaper:
    """The restart cleanup over the route's two E2B ledgers, each team with its own key (``teams``: a list of
    (role, key, ledger path)).

    E2B's listing lags a kill by some seconds (measured 2026-11-07: sandboxes killed a moment before were
    still listed), so the cleanup lists again every ``poll_s`` for up to ``settle_s`` until the killed
    sandboxes are gone; what is still listed then, or could not be killed, is unconfirmed.
    """

    def __init__(self, teams, module=None, *, settle_s=60.0, poll_s=3.0):
        self.teams = teams
        self.module = module
        self.settle_s = settle_s
        self.poll_s = poll_s

    def _sdk(self):
        if self.module is None:
            import e2b
            self.module = e2b
        return self.module

    async def _left(self, e2b, api_key, run_id, role, ids):
        deadline = time.monotonic() + self.settle_s
        while True:
            left = {info.sandbox_id for info in await list_tagged(e2b, api_key, run_id, role)}
            if not (left & set(ids)) or time.monotonic() >= deadline:
                return left
            await asyncio.sleep(self.poll_s)

    async def reap(self, run_id):
        e2b = self._sdk()
        cls = getattr(e2b.AsyncSandbox, "_cls", e2b.AsyncSandbox)
        stopped = unconfirmed = 0
        detail = {}
        for role, api_key, ledger_path in self.teams:
            ledger = Ledger(ledger_path)
            ids = ledger.open_ids(run_id)
            listed = [info.sandbox_id for info in await list_tagged(e2b, api_key, run_id, role)]
            ids += [sid for sid in listed if sid not in ids]
            killed, gone, failed = [], [], []
            for sid in ids:
                try:
                    found = await cls.kill(sid, api_key=api_key)
                except Exception as exc:  # noqa: BLE001  (finish the sweep, then count it unconfirmed)
                    failed.append((sid, type(exc).__name__))
                    continue
                (killed if found else gone).append(sid)
            left = await self._left(e2b, api_key, run_id, role, killed + gone) if ids else set()
            for sid in killed + gone:
                if sid not in left:
                    ledger.add("ended", sid, run=run_id, role=role, how="killed" if sid in killed else "gone")
            role_unconfirmed = len(left | {sid for sid, _ in failed})
            stopped += len([sid for sid in killed if sid not in left])
            unconfirmed += role_unconfirmed
            detail[role] = {"ledger_open": len(ids), "listed": len(listed), "killed": len(killed),
                            "already_gone": len(gone), "unconfirmed": role_unconfirmed}
        return {"stopped": stopped, "unconfirmed": unconfirmed, "teams": detail}
