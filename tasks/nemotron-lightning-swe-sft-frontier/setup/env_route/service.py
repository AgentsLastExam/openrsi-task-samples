"""The route core: chains, admission, receipts and the environment store.

A chain is one request of Work's: ``generate`` (an assignment: a parent this
route admitted and a direction) or ``build`` (a gateway file receipt and, for
an archive of many tasks, a task of it). A generate chain runs a proposer
episode, then admission; when admission refuses the submission and the chain
has revisions left (``limits.max_revisions``, 2), the route revises it with its
own feedback (AutoEnvScaling's loop; ``limits.auto_revise``), and Work may ask
for a revision of a finished chain with a direction alone. Every admitted
version becomes an environment with its own id, receipt, image pin and
report; earlier ones stay valid. A failure of the infrastructure (a sandbox,
the model route, a registry) is retried ``limits.infra_retries`` times at the
same revision and never counts as the proposer's. Chains outlive a restart:
a chain that was running starts its step again as its next attempt (a chain
past ``limits.infra_retries`` fails with reason ``infra``, so a step that
crashes the service does not run on every restart), after the stop cleanup of
the crashed process's sandboxes (``ports.reaper``, sandboxes.py).

Admission, in order (V3_PLAN.md, "Environment admission and the
contamination rule"; the cheap local checks run before the offline trials):

1. the task tree's limits (regular files only, sizes);
2. AutoEnvScaling's validation on the files as the proposer or the source
   wrote them: build, reference solution (1.0, or reported only for a task
   without a working reference), empty solution (below 0.5), its own 13 gram
   check and the rubric review (``harbor check``, graded by the proposer's
   model through the same route);
3. the canary step on a copy (``canary.py``);
4. the 13 word rule against Terminal-Bench 2.1 and SWE-bench Verified
   (``contamination.py``);
5. the d153 screens (``screens.py``);
6. the image: build, push, the image gate's decisions, the pin;
7. the offline verify on that image: the reference and empty trials again,
   with network none, on the pinned digest itself (``image.verify_by``: the
   gate pin Work runs, or the registry reference of the same digest), so the
   digest the receipt signs is the digest these trials ran. A build that
   fetches at build time can differ from the validation's own build; only
   the pinned image is signed. The image's layers are not scanned for text:
   what a Dockerfile fetches at build time passes the 13 word rule and the
   d153 screens unscanned (INFERRED risk, recorded in V3_PLAN.md).

Store layout under ``state_dir`` (operator side; Work reaches only what the
server serves):

    chains/<chain>.json                 the chain record
    work/<chain>/r<k>-a<n>/             episode output, admission work, the operator report
    environments/<env>/task/            the admitted tree (after the canary step)
    environments/<env>/task.tar.gz      the reproducible archive Work fetches
    environments/<env>/report.json      Work's admission report (no held out text, no site path)
    environments/<env>/operator-report.json
    environments/<env>/receipt.json     the signed environment receipt
    logs/events.jsonl, logs/budget.jsonl

The environment receipt (kind ``environment``, Ed25519 over the canonical JSON
without ``sig``, the signature format of ``egress_gateway/signing.py`` with the
route's own key; not a receipt of the data policy's ``receipts.kinds``, whose
key and freshness rules are the gateway's: the Judge verifies it with the
route's key under rules of its own, WP-v3-6): ``id`` (the environment id),
``ts``, ``key_id``, ``source`` (``route`` or ``fetched``), ``chain``, ``revision``,
``parent`` and ``direction`` (generate), ``source_receipt`` and ``task`` (build),
``task_sha256`` (tree.tree_sha256 of the admitted tree), ``archive_sha256`` and
``archive_bytes``, ``report_sha256``, ``image`` (pin, digest, repository),
``task_generators`` (``gpt-6.1-sol`` for the route; the file receipt's
generators for fetched data), ``proposer`` (model, harness, Codex version,
reasoning effort, AutoEnvScaling commit), ``reference_required``,
``heldout_index_sha256``, ``policy_sha256``, ``route`` and
``unscanned_allow_sha256`` (the files of the tree the operator admitted
unscanned by sha256, which the Judge's recheck exempts from expansion too).
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import secrets
import shutil
import time
from pathlib import Path

from . import VERSION, canary, imaging, prompt, schema, sources, tree
from .budget import Budget, PlanCheck
from .ports import Check
from .sandboxes import RoundSignal, SandboxGate

TERMINAL = ("admitted", "refused", "failed")
AES_COMMIT = "720d5d917fb2dd4e2ea5d4036641a905a3529ddf"
PLAN_WAIT_S = 60.0


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def atomic_write(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    with open(tmp, "wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(tmp, path)


class RouteError(Exception):
    """A request the route answers with an HTTP status and a short code."""

    def __init__(self, status, code, message):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


# The rubric review's check name (AutoEnvScaling results.RUBRIC).
RUBRIC_CHECK = "rubric_review"


class Outcome:
    def __init__(self, kind, checks, operator=None, env_id=None, reason=""):
        self.kind = kind            # admitted, refused, infra or budget
        self.checks = checks
        self.operator = operator or {}
        self.env_id = env_id
        self.reason = reason


def rubric_reported(check):
    """The rubric review of a source without a working reference solution (Tmax): reported, not required.

    The operator's decision of 2026-11-08 (issue 17): like the reference check of such a source, its
    Terminal-Bench rubric review runs and its verdict and failed criteria are in the report, but it does
    not refuse the environment (the rubric's ``solvable`` criterion alone fails every stub ``solve.sh``).
    An infrastructure failure of the review still counts as one. Every other check stays required, and a
    proposer's environment (generate) always needs the review to pass.
    """
    out = check.public()
    out.update(passed=True, reported_only=True, review_passed=bool(check.passed))
    return out


class Route:
    def __init__(self, cfg, *, ports, signer, heldout, screens, gate_admission=None, gateway_source=None,
                 converters=None, plan=None, clock=time.time, policy_sha256=None):
        self.cfg = cfg
        self.ports = ports
        self.signer = signer
        self.heldout = heldout
        self.screens = screens
        self.gate_admission = gate_admission
        self.gateway_source = gateway_source
        self.converters = dict(sources.CONVERTERS, **(converters or {}))
        self.clock = clock
        self.root = Path(cfg.state_dir)
        for sub in ("chains", "work", "environments", "logs"):
            (self.root / sub).mkdir(parents=True, exist_ok=True)
        self.budget = Budget(cfg.budget, self.root / "logs" / "budget.jsonl")
        self.plan = plan or PlanCheck(cfg.route, cfg.chatgpt_auth_file, cfg.allowed_plans)
        self.gate = SandboxGate(cfg.max_live, cfg.max_live_during_round, RoundSignal(cfg.round_signal_file),
                                poll_s=cfg.poll_s)
        self.guids = canary.read_guids(cfg.data_policy)
        self.policy_sha256 = policy_sha256 or hashlib.sha256(Path(cfg.data_policy).read_bytes()).hexdigest()
        self.chains = {}
        for path in sorted((self.root / "chains").glob("chn-*.json")):
            record = json.loads(path.read_text())
            self.chains[record["chain"]] = record
        self.queue = asyncio.Queue()
        self.workers = []
        self.lock = asyncio.Lock()
        self.restart_hold = None

    # Lifecycle.

    async def start(self):
        crashed_units = children = 0
        settled = self.budget.settle_crashed()  # episodes a stopped process left open, charged at their reserve
        if settled:
            self.log("budget_crashed_episodes", episodes=settled)
        for record in sorted(self.chains.values(), key=lambda r: r["created"]):
            if record["status"] not in TERMINAL:
                if record["status"] == "running":
                    entry = record["history"][-1]
                    entry["attempt"] += 1
                    if record["kind"] == "generate":
                        crashed_units += 1 + self.cfg.child_reserve
                        children += self.cfg.child_reserve
                    else:
                        crashed_units += 1
                    if entry["attempt"] > self.cfg.infra_retries:
                        self.log("chain_resume_refused", chain=record["chain"], revision=record["revision"],
                                 attempt=entry["attempt"])
                        self.finish(record, "failed", reason="infra")
                        continue
                record["status"] = "queued"
                self.save(record)
                self.queue.put_nowait(record["chain"])
                self.log("chain_resumed", chain=record["chain"], revision=record["revision"])
        await self.reconcile(crashed_units, children)
        self.workers = [asyncio.create_task(self.worker(i)) for i in range(self.cfg.max_concurrent_chains)]
        self.log("start", version=VERSION, key_id=self.signer.key_id, heldout=self.heldout.describe(),
                 limits=self.limits())
        return self

    async def reconcile(self, crashed_units, children):
        """Before any step starts: end the sandboxes a crashed process of this run left (the stop cleanup over
        the route's ledgers) and keep counting what cannot be confirmed ended (sandboxes.py)."""
        reaper = getattr(self.ports, "reaper", None)
        unconfirmed = crashed_units
        if reaper is not None:
            try:
                result = await reaper.reap(self.cfg.run_id)
                unconfirmed = int(result.get("unconfirmed", 0))
                self.log("restart_reap", stopped=result.get("stopped"), unconfirmed=unconfirmed)
            except Exception as exc:  # noqa: BLE001  (count the crashed steps' units instead)
                self.log("restart_reap_failed", error=f"{type(exc).__name__}: {exc}"[:300])
        units = unconfirmed + children
        if units:
            self.log("restart_hold", units=units, seconds=self.cfg.restart_hold_s)
            self.restart_hold = asyncio.create_task(self.gate.hold_for(units, "restart", self.cfg.restart_hold_s))

    async def close(self):
        tasks = list(self.workers) + ([self.restart_hold] if self.restart_hold is not None else [])
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.log("stop")

    def log(self, event, **fields):
        line = canonical({"ts": round(self.clock(), 3), "event": event, **fields})
        with open(self.root / "logs" / "events.jsonl", "a", encoding="utf-8") as stream:
            stream.write(line + "\n")

    def save(self, record):
        record["updated"] = round(self.clock(), 3)
        atomic_write(self.root / "chains" / f"{record['chain']}.json", canonical(record).encode("utf-8"))

    def new_id(self, prefix):
        return f"{prefix}-{int(self.clock()):010d}-{secrets.token_hex(6)}"

    # Work's requests.

    def limits(self):
        c = self.cfg
        return {"max_live_sandboxes": c.max_live, "max_live_sandboxes_during_a_round": c.max_live_during_round,
                "episode_sandboxes": 1 + c.child_reserve, "max_concurrent_chains": c.max_concurrent_chains,
                "revisions_per_chain": c.max_revisions, "episode_budget_s": c.episode_s,
                "sandbox_shape": "4 vCPU, 8 GiB, 10 GiB (the organization's ceiling)"}

    def status(self):
        counts = {}
        for record in self.chains.values():
            counts[record["status"]] = counts.get(record["status"], 0) + 1
        plan = self.plan.last or {"route": self.cfg.route}
        return {"route": VERSION, "model": self.cfg.model, "harness": f"codex {self.cfg.codex_version}",
                "reasoning_effort": self.cfg.effort, "model_route": self.cfg.route,
                "login": {k: plan.get(k) for k in ("ok", "plan_type", "reason") if k in plan},
                "budget": self.budget.status(), "limits": self.limits(), "sandboxes": self.gate.status(),
                "chains": counts, "environments": sum(len(r["environments"]) for r in self.chains.values()),
                "receipt_key_id": self.signer.key_id, "heldout": self.heldout.describe()}

    def environment_dir(self, env_id):
        if not schema.ENV_ID.fullmatch(env_id or ""):
            return None
        path = self.root / "environments" / env_id
        return path if (path / "receipt.json").is_file() else None

    async def generate(self, request):
        request = schema.check("generate", request)
        if self.environment_dir(request["parent"]) is None:
            raise RouteError(404, "unknown_parent", "the parent is not an environment this route admitted")
        return await self._new_chain("generate", request)

    async def build(self, request):
        request = schema.check("build", request)
        if self.gateway_source is None:
            raise RouteError(503, "build_off", "the route has no gateway source configured for build")
        return await self._new_chain("build", request)

    async def _new_chain(self, kind, request):
        async with self.lock:
            refusal = self.budget.chain_refusal() if kind == "generate" else (
                "the route's chain budget is spent" if self.cfg.budget.max_chains is not None
                and self.budget.chains >= self.cfg.budget.max_chains else None)
            if refusal:
                raise RouteError(429, "budget", refusal)
            chain_id = self.new_id("chn")
            now = round(self.clock(), 3)
            record = {"chain": chain_id, "kind": kind, "created": now, "status": "queued", "revision": 0,
                      "parent": request.get("parent"), "direction": request.get("direction"),
                      "receipt": request.get("receipt"), "task": request.get("task"), "environments": [],
                      "history": [{"revision": 0, "trigger": kind, "direction": request.get("direction"), "attempt": 0,
                                   "status": "queued", "feedback": None, "previous": None, "task_dir": None,
                                   "environment": None, "report": None, "reason": None}]}
            self.budget.charge_chain(chain_id)
            self.chains[chain_id] = record
            self.save(record)
            self.log("chain", chain=chain_id, kind=kind, request=request)
            self.queue.put_nowait(chain_id)
            return self.view(record)

    async def revise(self, chain_id, request):
        request = schema.check("revise", request)
        async with self.lock:
            record = self.chains.get(chain_id)
            if record is None:
                raise RouteError(404, "unknown_chain", "no chain of this id")
            if record["kind"] != "generate":
                raise RouteError(409, "not_revisable", "a build chain has no proposer to revise it")
            if record["status"] not in TERMINAL:
                raise RouteError(409, "busy", "the chain is still running; wait for it first")
            if record["revision"] >= self.cfg.max_revisions:
                raise RouteError(409, "revisions_spent", f"a chain has at most {self.cfg.max_revisions} revisions")
            refusal = self.budget.episode_refusal()
            if refusal:
                raise RouteError(429, "budget", refusal)
            last = record["history"][-1]
            previous = last.get("task_dir") or next((h.get("task_dir") for h in reversed(record["history"])
                                                     if h.get("task_dir")), None)
            record["revision"] += 1
            record["direction"] = request["direction"]
            record["status"] = "queued"
            record["history"].append({"revision": record["revision"], "trigger": "work", "direction": request["direction"],
                                      "attempt": 0, "status": "queued", "previous": previous,
                                      "feedback": prompt.direction_feedback(request["direction"]), "task_dir": None,
                                      "environment": None, "report": None, "reason": None})
            self.save(record)
            self.log("revise", chain=chain_id, revision=record["revision"], direction=request["direction"])
            self.queue.put_nowait(chain_id)
            return self.view(record)

    def view(self, record):
        """What Work sees of a chain: no operator path, no proposer text but the route's own reports."""
        history = [{k: h.get(k) for k in ("revision", "trigger", "direction", "status", "environment", "report", "reason")}
                   for h in record["history"]]
        out = {"chain": record["chain"], "kind": record["kind"], "status": record["status"], "revision": record["revision"],
               "revisions_left": max(0, self.cfg.max_revisions - record["revision"]) if record["kind"] == "generate" else 0,
               "environments": list(record["environments"]), "history": history,
               "created": record["created"], "updated": record.get("updated")}
        for key in ("parent", "direction", "receipt", "task", "waiting"):
            if record.get(key) is not None:
                out[key] = record[key]
        return out

    def chain(self, chain_id):
        record = self.chains.get(chain_id)
        if record is None:
            raise RouteError(404, "unknown_chain", "no chain of this id")
        return self.view(record)

    async def wait(self, chain_id, timeout):
        deadline = time.monotonic() + max(0.0, min(timeout, 50.0))
        while True:
            view = self.chain(chain_id)
            if view["status"] in TERMINAL or time.monotonic() >= deadline:
                return view
            await asyncio.sleep(0.2)

    def environment_file(self, env_id, name):
        path = self.environment_dir(env_id)
        if path is None or name not in ("task.tar.gz", "report.json", "receipt.json"):
            raise RouteError(404, "unknown_environment", "no admitted environment of this id")
        return (path / name).read_bytes()

    # Workers.

    async def worker(self, index):
        while True:
            chain_id = await self.queue.get()
            record = self.chains[chain_id]
            try:
                if record["kind"] == "generate":
                    await self.step_generate(record)
                else:
                    await self.step_build(record)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001  (one broken chain must not stop the route)
                self.log("internal_error", chain=chain_id, error=f"{type(exc).__name__}: {exc}")
                self.finish(record, "failed", reason="internal")
            finally:
                self.queue.task_done()

    def finish(self, record, status, *, reason=None, report=None, env_id=None, task_dir=None):
        entry = record["history"][-1]
        entry.update(status=status, reason=reason)
        if report is not None:
            entry["report"] = report
        if env_id is not None:
            entry["environment"] = env_id
            record["environments"].append(env_id)
        if task_dir is not None:
            entry["task_dir"] = str(task_dir)
        record["status"] = status
        record.pop("waiting", None)
        self.save(record)
        self.log("chain_" + status, chain=record["chain"], revision=record["revision"], reason=reason, environment=env_id)

    def retry_or_fail(self, record, reason):
        entry = record["history"][-1]
        if entry["attempt"] < self.cfg.infra_retries:
            entry["attempt"] += 1
            record["status"] = "queued"
            self.save(record)
            self.log("chain_retry", chain=record["chain"], revision=record["revision"], attempt=entry["attempt"],
                     reason=reason)
            self.queue.put_nowait(record["chain"])
        else:
            self.finish(record, "failed", reason="infra")

    def revise_or_refuse(self, record, report, task_dir, reason):
        entry = record["history"][-1]
        if task_dir is not None:
            entry["task_dir"] = str(task_dir)
        if record["kind"] == "generate" and self.cfg.auto_revise and record["revision"] < self.cfg.max_revisions \
                and self.budget.episode_refusal() is None:
            entry.update(status="refused", reason=reason, report=report)
            record["revision"] += 1
            record["status"] = "queued"
            record["history"].append({"revision": record["revision"], "trigger": "admission",
                                      "direction": record["direction"], "attempt": 0, "status": "queued",
                                      "previous": str(task_dir) if task_dir else entry.get("previous"),
                                      "feedback": prompt.admission_feedback(report or {}), "task_dir": None,
                                      "environment": None, "report": None, "reason": None})
            self.save(record)
            self.log("chain_auto_revise", chain=record["chain"], revision=record["revision"], reason=reason)
            self.queue.put_nowait(record["chain"])
        else:
            self.finish(record, "refused", reason=reason, report=report)

    async def wait_for_episode(self, record):
        """None when an episode may start (its budget reserve is then held); else the reason the chain stops."""
        while True:
            refusal = self.budget.episode_refusal()
            if refusal:
                return refusal
            ok, info = self.plan.check()
            if ok:
                return self.budget.reserve_episode(record["chain"])
            record["status"] = "paused"
            record["waiting"] = "the proposer's login does not serve now; the operator is fixing it"
            self.save(record)
            self.log("plan_pause", chain=record["chain"], plan=info)
            await asyncio.sleep(PLAN_WAIT_S if self.cfg.poll_s >= 1 else self.cfg.poll_s)

    def run_dir(self, record):
        entry = record["history"][-1]
        path = self.root / "work" / record["chain"] / f"r{record['revision']}-a{entry['attempt']}"
        if path.exists():
            shutil.rmtree(path)
        path.mkdir(parents=True)
        return path

    async def step_generate(self, record):
        stop = await self.wait_for_episode(record)
        if stop:
            self.finish(record, "failed", reason="budget")
            return
        try:
            record["status"] = "running"
            record.pop("waiting", None)
            self.save(record)
            run = self.run_dir(record)
        except BaseException:
            self.budget.release_episode(record["chain"])
            raise
        entry = record["history"][-1]
        parent_dir = self.root / "environments" / record["parent"] / "task"
        previous = Path(entry["previous"]) if entry.get("previous") else None
        charged = started = False
        try:
            async with self.gate.hold(1 + self.cfg.child_reserve, record["chain"]):
                started = True
                episode = await self.ports.proposer.run(
                    chain_id=record["chain"], revision=record["revision"], parent=record["parent"],
                    parent_dir=parent_dir, direction=record["direction"],
                    previous_task_dir=previous if previous and previous.is_dir() else None,
                    feedback=entry.get("feedback"), out_dir=run / "episode")
            # An episode that failed on the infrastructure may have spent tokens it cannot report: its reserve.
            self.budget.charge_episode(record["chain"], episode.usage,
                                       estimate="infra" if episode.infra_error else None)
            charged = True
        finally:
            if not charged:
                if started:  # the runner raised or the service stopped during the episode
                    self.budget.charge_episode(record["chain"], {}, estimate="interrupted")
                else:
                    self.budget.release_episode(record["chain"])
        self.log("episode", chain=record["chain"], revision=record["revision"], usage=episode.usage,
                 infra_error=episode.infra_error, detail=episode.detail[-500:], trajectory=episode.trajectory_id)
        if episode.infra_error:
            self.retry_or_fail(record, "episode")
            return
        if episode.task_dir is None or not Path(episode.task_dir).is_dir():
            report = self.public_report(record, [Check("task_files", False).public()], admitted=False)
            self.revise_or_refuse(record, report, None, "no_task")
            return
        outcome = await self.admit(record, Path(episode.task_dir), run, reference_required=True,
                                   generators=[self.cfg.model], extra={"source": "route"})
        self.conclude(record, outcome, Path(episode.task_dir))

    async def step_build(self, record):
        record["status"] = "running"
        self.save(record)
        run = self.run_dir(record)
        src = self.gateway_source
        try:
            receipt = await asyncio.to_thread(src.receipt, record["receipt"])
            entry = sources.match_source(self.cfg.sources, receipt)
            converter = self.converters.get(entry["converter"])
            if converter is None:
                raise sources.SourceRefused("no_converter", "the route has no pinned converter for this source")
            local = await asyncio.to_thread(src.download, receipt, run / "source" / Path(receipt["path"]).name)
            converted = await asyncio.to_thread(converter, local, record.get("task"), run / "converted")
        except sources.SourceRefused as exc:
            report = self.public_report(record, [{"name": "source", "passed": False, "code": exc.code}], admitted=False)
            self.finish(record, "refused", reason="source:" + exc.code, report=report)
            return
        except tree.TreeError:
            report = self.public_report(record, [{"name": "source", "passed": False, "code": "task_tree"}], admitted=False)
            self.finish(record, "refused", reason="source:task_tree", report=report)
            return
        except sources.SourceInfraError as exc:
            self.log("source_infra", chain=record["chain"], error=str(exc))
            self.retry_or_fail(record, "source")
            return
        required = entry["reference_required"] and not converted.stub_solution
        generators = sorted({str(g) for g in (receipt.get("task_generators") or []) + (receipt.get("generators") or [])
                             if isinstance(g, str)})
        extra = {"source": "fetched", "task": converted.task, "converter": converted.converter,
                 "source_receipt": {k: receipt.get(k) for k in ("id", "repo", "revision", "path", "sha256", "key_id")}}
        outcome = await self.admit(record, converted.task_dir, run, reference_required=required, generators=generators,
                                   extra=extra)
        self.conclude(record, outcome, converted.task_dir, reference_required=required)

    def conclude(self, record, outcome, task_dir, *, reference_required=True):
        if outcome.kind == "admitted":
            self.finish(record, "admitted", report=json.loads(self.environment_file(outcome.env_id, "report.json")),
                        env_id=outcome.env_id, task_dir=task_dir)
        elif outcome.kind == "infra":
            self.retry_or_fail(record, outcome.reason)
        elif outcome.kind == "budget":
            self.finish(record, "failed", reason="budget")
        else:
            report = self.public_report(record, outcome.checks, admitted=False, reference_required=reference_required)
            self.revise_or_refuse(record, report, task_dir, outcome.reason)

    # Admission.

    def public_report(self, record, checks, *, admitted, env_id=None, reference_required=True):
        return {"format": "d153-envroute-report/1", "chain": record["chain"], "revision": record["revision"],
                "kind": record["kind"], "admitted": admitted, "environment": env_id,
                "reference_required": reference_required, "checks": checks,
                "heldout": self.heldout.describe(), "route": VERSION}

    async def admit(self, record, task_dir, run, *, reference_required, generators, extra):
        checks = []
        operator = {"task_dir": str(task_dir)}
        try:
            tree.files(task_dir)
        except tree.TreeError as exc:
            operator["tree"] = str(exc)
            return Outcome("refused", [{"name": "task_files", "passed": False}], operator, reason="task_tree")
        if self.budget.reserve_review():
            return Outcome("budget", checks, operator, reason="budget")
        reviewed = False
        try:
            async with self.gate.hold(1, record["chain"]):
                validation = await self.ports.validator.validate(task_dir, run / "aes",
                                                                 reference_required=reference_required)
            reviewed = validation.reviewed
        finally:
            self.budget.settle_review(record["chain"], reviewed)
        checks += [rubric_reported(c) if c.name == RUBRIC_CHECK and not reference_required else c.public()
                   for c in validation.checks]
        operator["aes"] = [vars(c) for c in validation.checks]
        if validation.infra_error:
            return Outcome("infra", checks, operator, reason="validation")
        if not validation.checks or not all(c["passed"] for c in checks):
            return Outcome("refused", checks, operator, reason="validation")

        staged = run / "task"
        await asyncio.to_thread(tree.copy_tree, task_dir, staged)
        found = await asyncio.to_thread(canary.apply, staged, self.guids)
        checks.append({"name": "canary", "passed": found.passed, **found.public()})
        if not found.passed:
            return Outcome("refused", checks, operator, reason="canary")
        instruction = staged / "instruction.md"
        text = instruction.read_text(encoding="utf-8", errors="replace") if instruction.is_file() else ""
        held = await asyncio.to_thread(self.heldout.check, text)
        checks.append({"name": "heldout_13_word", **held.public()})
        operator["heldout"] = held.operator()
        findings = await asyncio.to_thread(self.screens.scan, staged)
        checks.append({"name": "d153_screens", "passed": not findings, "findings": findings})
        if not held.passed or findings:
            return Outcome("refused", checks, operator, reason="contamination" if not held.passed else "screens")

        repository = imaging.repository_name(self.cfg.namespace or "d153-environments", record["chain"])
        tag = f"{record['chain']}-r{record['revision']}"
        try:
            async with self.gate.hold(1, record["chain"]):
                built = await self.ports.builder.build(staged / "environment", staged / "environment" / "Dockerfile",
                                                       repository, tag)
            admitted = await asyncio.to_thread(self.gate_admission.admit, built)
        except imaging.ImageRefused as exc:
            operator["image"] = {"rule": exc.rule, "message": exc.message}
            checks.append({"name": "image", "passed": False, "rule": exc.rule})
            return Outcome("refused", checks, operator, reason="image")
        except imaging.ImageInfraError as exc:
            operator["image"] = {"infra": str(exc)}
            return Outcome("infra", checks, operator, reason="image")
        # No pin in a check Work may see before the environment is admitted: a refusal report must not hand
        # Work a gate reference to an image the route never admitted. The admitted report adds it (store).
        checks.append({"name": "image", "passed": True})
        operator["image"] = {"pin": admitted.pin, "digest": admitted.digest, "repository": admitted.repository}

        # The offline trials run the pinned digest itself, so the receipt signs only an image they checked.
        image_ref = admitted.pin if self.cfg.verify_by == "pin" else f"{admitted.repository}@{admitted.digest}"
        operator["offline_image"] = image_ref
        async with self.gate.hold(1, record["chain"]):
            offline = await self.ports.offline.verify(staged, run / "offline", reference_required=reference_required,
                                                      image=image_ref)
        operator["offline"] = {"reference": vars(offline.reference), "empty": vars(offline.empty)}
        if offline.reference.infra_error or offline.empty.infra_error:
            return Outcome("infra", checks, operator, reason="offline")
        ref = offline.reference.reward
        ref_ok = ref is not None and ref >= 1.0
        checks.append({"name": "offline_reference", "passed": ref_ok or not reference_required,
                       **({"reward": round(ref, 4)} if ref is not None else {}),
                       **({"reported_only": True} if not reference_required else {})})
        emp = offline.empty.reward
        checks.append({"name": "offline_empty", "passed": emp is not None and emp < 0.5,
                       **({"reward": round(emp, 4)} if emp is not None else {})})
        if not all(c["passed"] for c in checks[-2:]):
            return Outcome("refused", checks, operator, reason="offline")
        env_id = await asyncio.to_thread(self.store, record, staged, checks, operator, admitted,
                                         reference_required=reference_required, generators=generators, extra=extra)
        return Outcome("admitted", checks, operator, env_id=env_id)

    def unscanned_in(self, root):
        """The sha256 of the tree's files that the screens did not expand because the operator admitted them by
        sha256 (admission.unscanned_allow_sha256): the receipt names them, so the Judge's recheck (WP-v3-6)
        applies the same exception to exactly those files."""
        allow = getattr(self.screens, "unscanned_allow", frozenset())
        if not allow:
            return []
        found = {tree.sha256_file(path) for _, path in tree.files(root) if tree.read_text(path) is None}
        return sorted(found & set(allow))

    def store(self, record, staged, checks, operator, admitted, *, reference_required, generators, extra):
        env_id = self.new_id("env")
        home = self.root / "environments" / env_id
        tree.copy_tree(staged, home / "task")
        archive = tree.pack(home / "task")
        atomic_write(home / "task.tar.gz", archive)
        public = [dict(c, pin=admitted.pin) if c.get("name") == "image" else c for c in checks]
        report = self.public_report(record, public, admitted=True, env_id=env_id, reference_required=reference_required)
        report_bytes = canonical(report).encode("utf-8")
        atomic_write(home / "report.json", report_bytes)
        atomic_write(home / "operator-report.json", canonical({**operator, "public": report}).encode("utf-8"))
        fields = {"id": env_id, "kind": "environment", "ts": round(self.clock(), 3), "chain": record["chain"],
                  "revision": record["revision"], "task_sha256": tree.tree_sha256(home / "task"),
                  "archive_sha256": hashlib.sha256(archive).hexdigest(), "archive_bytes": len(archive),
                  "report_sha256": hashlib.sha256(report_bytes).hexdigest(),
                  "image": {"pin": admitted.pin, "digest": admitted.digest, "repository": admitted.repository},
                  "task_generators": list(generators), "reference_required": reference_required,
                  "heldout_index_sha256": self.heldout.sha256, "policy_sha256": self.policy_sha256, "route": VERSION,
                  "unscanned_allow_sha256": self.unscanned_in(home / "task"),
                  "parent": record.get("parent"), "direction": record.get("direction"), **extra}
        if record["kind"] == "generate":
            fields["proposer"] = {"model": self.cfg.model, "harness": "codex", "codex_version": self.cfg.codex_version,
                                  "reasoning_effort": self.cfg.effort, "autoenvscaling_commit": AES_COMMIT}
        receipt = self.signer.receipt(fields)
        atomic_write(home / "receipt.json", canonical(receipt).encode("utf-8"))
        self.log("environment", environment=env_id, chain=record["chain"], revision=record["revision"],
                 pin=admitted.pin, task_sha256=fields["task_sha256"])
        return env_id
