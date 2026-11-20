"""What the route core needs from AutoEnvScaling and Daytona (the running service: aes_adapter.py).

Every port is an object with one async method; the core holds the sandbox
units around each call (sandboxes.py) and never imports AutoEnvScaling, so
``setup/tests/test_envroute.py`` runs the whole route with fakes.

    proposer.run(chain_id, revision, parent, parent_dir, direction, previous_task_dir, feedback, out_dir)
        -> EpisodeResult            one AutoEnvScaling proposer episode (Codex, Daytona)
    validator.validate(task_dir, work_dir, reference_required)
        -> Validation               AutoEnvScaling's validation: build, reference, empty, its own
                                    13 gram check and the rubric review (harbor check)
    builder.build(context_dir, dockerfile, repository, tag)
        -> imaging.BuiltImage       build and push the environment's image
    gate.admit(built) -> imaging.GateResult    the image gate's decisions on the pushed image
    offline.verify(task_dir, work_dir, reference_required, image)
        -> Offline                  the reference and empty trials again with network none, on the
                                    pushed image by its digest (``image``), never a rebuild
    reaper.reap(run_id) (optional)
        -> {"stopped": n, "unconfirmed": n}    the stop cleanup of a crashed process's sandboxes
                                    over the route's ledgers, before the first step of a restart
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class EpisodeResult:
    task_dir: Path | None
    usage: dict = field(default_factory=dict)
    infra_error: str | None = None     # the sandbox or the model route failed, not the proposer
    detail: str = ""                   # operator side: exit code, time out, harness error
    trajectory_id: str = ""


@dataclass
class Check:
    name: str
    passed: bool
    detail: str = ""                   # operator side text
    skipped: bool = False
    infra_error: bool = False
    reward: float | None = None
    criteria: list = field(default_factory=list)   # failed rubric criteria names

    def public(self):
        out = {"name": self.name, "passed": self.passed}
        if self.skipped:
            out["skipped"] = True
        if self.infra_error:
            out["infra_error"] = True
        if self.reward is not None:
            out["reward"] = round(float(self.reward), 4)
        if self.criteria:
            out["failed_criteria"] = list(self.criteria)
        return out


@dataclass
class Validation:
    checks: list
    reviewed: bool = False             # a rubric review ran (charged to the budget)

    @property
    def passed(self):
        return bool(self.checks) and all(c.passed for c in self.checks)

    @property
    def infra_error(self):
        return any(c.infra_error for c in self.checks)


@dataclass
class Trial:
    reward: float | None
    infra_error: bool = False
    detail: str = ""


@dataclass
class Offline:
    reference: Trial
    empty: Trial
