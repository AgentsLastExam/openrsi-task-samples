"""The AutoEnvScaling fork glue of the running route (``lightning-main`` at 720d5d9).

Imported only by ``serve`` and ``check --aes`` on the operator host, in a venv
with the pinned AutoEnvScaling tree installed (the tree of
``environment/rl/autoenvscaling.tar.gz``, ``tree_sha256`` of
``environment/rl/rl-pins.json``; ``check`` compares the installed tree's
digest), Harbor 0.23.0 and the Daytona SDK it pins. The core never imports
it, so the offline tests run the route with fakes; ``setup/tests/
test_envroute_aes.py`` runs this glue against fakes of Daytona and Codex
when AutoEnvScaling is importable.

What it reuses, and what it changes (decision 8: no solver feedback):

* Proposer: ``proposer.episode.EpisodeRunner`` with the Codex harness, the
  sandbox from ``settings.sandbox`` (Daytona, the PROPOSER organization's key
  and ledger, 4 vCPU and 8 GiB, the fork's stop cleanup), the fork's
  ``proposer_state`` memory and tools carried from episode to episode
  (concurrent chains share it: read and saved under a lock, each save merged
  per file against the state the episode started from and swapped in by
  renames, ``merge_state``, instead of the fork's whole copy). The
  workspace holds the parent environment only (no ``past_rollouts`` content),
  the staged ``assignment/`` holds the parent and the direction only, and the
  prompt is ``prompt.build_prompt`` (no pass rate, no failure summary, no
  solver tool). The prompt is swapped through a context variable around the
  fork's module level ``build_prompt``, so the fork's code stays unchanged.
* Validation: ``validation.admission.validate`` with the rubric reviewer of
  ``pipeline.reviewer_spec`` (Harbor's Codex agent on the proposer's route)
  and a held out index built from the local Terminal-Bench 2.1 and SWE-bench
  Verified instructions; for a source without a working reference solution
  the reference and empty trials run through ``HarborRunner`` and the rubric
  review alone through ``validate``.
* Offline verify: the same two trials through ``HarborRunner`` on a copy whose
  ``task.toml`` says ``network_mode = "no-network"`` (Harbor 0.23.0's Daytona
  environment then blocks all network) and ``docker_image`` names the pushed
  image by its digest, which Harbor then runs as built instead of building
  the Dockerfile again (``force_build`` stays off).
* Image build on Daytona: ``DaytonaBuilder`` builds to a tarball in a sandbox
  that holds no credential; the operator host pushes it (INFERRED, not yet
  tried).
* Restart: ``DaytonaReaper`` runs the fork's stop cleanup (``aes daytona reap
  --run``) over both ledgers with each organization's key; on E2B
  (``sandbox_provider = "e2b"``) ``e2b_route.E2BReaper`` does the same over
  the route's own ledgers and run tags (the fork's E2B backend has neither).

E2B. With ``sandbox_provider = "e2b"`` the two organizations are two E2B
teams (``[e2b]`` and ``[e2b.proposer]``, a key each): ``E2B_API_KEY`` of the
process is the admission team's (Harbor's E2B trials and the builder read it),
the proposer's backend gets ``e2b_route.KeyedE2B`` with the proposer team's
key, and the episode runner's host environment carries only that key, which
the fork forwards into the proposer sandbox for its child trials. Every
sandbox the route's process creates is tagged with the run and its role and
written to that team's ledger (``e2b_route``).
* Tmax: ``baselines.tmax.convert`` for the ``tmax-zip`` converter.

Two organizations. Any key of a Daytona organization can exec into any of its
sandboxes (measured 2026-10-30), and the proposer has open internet and its
organization's key inside its sandbox (its child trials need it). So the
proposer sandboxes and their child trials run in the PROPOSER organization
(``[daytona.proposer]``), and everything admission runs (the validation and
rubric review trials, the offline trials, the Daytona builder) runs in the ADMISSION organization (``[daytona]``), whose key
never enters a proposer sandbox. ``check`` refuses a configuration where the
two keys or organization names are the same.

Environment the route sets for the fork (from its configuration; secrets
come from files and are never printed): ``OPENAI_API_KEY`` (the proposer
gateway's token), ``AES_CODEX_BASE_URL_FILE``, ``AES_CODEX_REASONING_EFFORT``
xhigh, ``AES_CODEX_CONTEXT_WINDOW``, ``DAYTONA_API_KEY_FILE`` (the admission
organization's key, for the host's Harbor trials and builder),
``DAYTONA_PROPOSER_API_KEY_FILE`` (the proposer organization's key),
``DAYTONA_API_URL``, ``DAYTONA_TARGET``, ``AES_DAYTONA_LEDGER`` (the admission
ledger), ``AES_RUN_ID``, ``AES_PROPOSER_BLOCKED_HOSTS``,
``AES_BLOCKED_URL_PATTERNS`` and, when configured, ``SERPER_API_KEY``.
``DAYTONA_API_KEY`` is removed. The proposer's episode runner gets its own
copy of that environment without ``DAYTONA_API_KEY_FILE`` and with the
proposer ledger (``proposer_environment``), and its sandbox backend is built
with the proposer key, so only the proposer key reaches a proposer sandbox.
"""
from __future__ import annotations

import asyncio
import contextvars
import json
import os
import re
import shutil
import tarfile
import tomllib
import zipfile
from pathlib import Path
from types import SimpleNamespace

from . import prompt, tree
from .ports import Check, EpisodeResult, Offline, Trial, Validation
from .sources import Converted, SourceRefused

PROMPT = contextvars.ContextVar("d153_envroute_prompt", default=None)
# A rubric criterion's name as Work's report and the proposer's feedback may show it.
CRITERION = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
# Build to a tarball without pushing: the builder sandbox holds no registry credential (DaytonaBuilder).
DEFAULT_BUILDER_ARGV = ("/kaniko/executor", "--context", "dir://{context}", "--dockerfile", "{dockerfile}",
                        "--destination", "{repository}:{tag}", "--no-push", "--tar-path", "{tar_path}")
BUILDER_TAR = "image.tar"


def configure_environment(cfg, env=None):
    """Point the fork at the route's model route and its admission organization (see the module text)."""
    env = os.environ if env is None else env
    env.pop("DAYTONA_API_KEY", None)
    env.pop("E2B_API_KEY", None)
    env["OPENAI_API_KEY"] = cfg.secret(cfg.proposer_token_file, "proposer gateway token")
    if cfg.base_url_file is not None:
        env["AES_CODEX_BASE_URL_FILE"] = str(cfg.base_url_file)
    env["AES_CODEX_REASONING_EFFORT"] = cfg.effort
    if cfg.context_window:
        env["AES_CODEX_CONTEXT_WINDOW"] = str(int(cfg.context_window))
    admission_key = cfg.secret(cfg.key_file, f"admission organization's {cfg.provider} key")  # mode checked here
    proposer_key = cfg.secret(cfg.proposer_key_file, f"proposer organization's {cfg.provider} key")
    if admission_key == proposer_key and not cfg.shared_team:  # e2b.shared_team: operator decision D3
        from .config import ConfigError
        raise ConfigError(f"the proposer's {cfg.provider} key is the admission key; the proposer needs an "
                          "organization of its own")
    Path(cfg.ledger).parent.mkdir(parents=True, exist_ok=True)
    if cfg.provider == "e2b":
        # The SDK and Harbor's E2B environment read the process key: the admission team's. The proposer's
        # backend passes its own key on every call (e2b_route.KeyedE2B).
        for name in ("DAYTONA_API_KEY_FILE", "DAYTONA_PROPOSER_API_KEY_FILE", "AES_DAYTONA_LEDGER"):
            env.pop(name, None)
        env["E2B_API_KEY"] = admission_key
    else:
        env["DAYTONA_API_KEY_FILE"] = str(cfg.daytona_key_file)
        env["DAYTONA_PROPOSER_API_KEY_FILE"] = str(cfg.proposer_daytona_key_file)
        if cfg.daytona_api_url:
            env["DAYTONA_API_URL"] = cfg.daytona_api_url
        if cfg.daytona_target:
            env["DAYTONA_TARGET"] = cfg.daytona_target
        env["AES_DAYTONA_LEDGER"] = str(cfg.ledger)
    env["AES_RUN_ID"] = cfg.run_id
    if cfg.blocked_hosts:
        env["AES_PROPOSER_BLOCKED_HOSTS"] = ",".join(cfg.blocked_hosts)
    if cfg.blocked_url_patterns:
        env["AES_BLOCKED_URL_PATTERNS"] = ",".join(cfg.blocked_url_patterns)
    if cfg.serper_key_file is not None:
        env["SERPER_API_KEY"] = cfg.secret(cfg.serper_key_file, "web search key")
    else:
        env.pop("SERPER_API_KEY", None)
    for name in ("AES_SOLVER_BASE_URL", "AES_SOLVER_MODEL", "AES_SOLVER_API_KEY"):
        env.pop(name, None)  # decision 5: no in episode solver tool
    return env


def proposer_environment(cfg, env=None):
    """The episode runner's host environment: no admission key at all, the proposer key and ledger only."""
    out = dict(os.environ if env is None else env)
    for name in ("DAYTONA_API_KEY", "DAYTONA_API_KEY_FILE", "E2B_API_KEY"):
        out.pop(name, None)
    Path(cfg.proposer_ledger).parent.mkdir(parents=True, exist_ok=True)
    if cfg.provider == "e2b":
        # Forwarded into the proposer sandbox for its child trials (the fork's TOOL_ENV): the proposer team's key.
        out.pop("DAYTONA_PROPOSER_API_KEY_FILE", None)
        out.pop("AES_DAYTONA_LEDGER", None)
        out["E2B_API_KEY"] = cfg.secret(cfg.proposer_key_file, "proposer organization's e2b key")
        return out
    out["DAYTONA_PROPOSER_API_KEY_FILE"] = str(cfg.proposer_daytona_key_file)
    out["AES_DAYTONA_LEDGER"] = str(cfg.proposer_ledger)
    return out


def proposer_backend(cfg, settings, host_env):
    """The proposer sandboxes' backend: the proposer organization's key and ledger."""
    if cfg.provider == "e2b":
        import e2b

        from autoenvscaling.sandbox.e2b_backend import E2BBackend

        from .e2b_route import KeyedE2B, Ledger
        keyed = KeyedE2B(e2b, host_env["E2B_API_KEY"], run_id=cfg.run_id, role="proposer",
                         ledger=Ledger(cfg.proposer_ledger), extra_tags=cfg.sandbox_metadata)
        return E2BBackend.from_settings(settings.sandbox, host_env=host_env, e2b_module=keyed)
    from autoenvscaling.sandbox.daytona_backend import DaytonaBackend
    from autoenvscaling.sandbox.daytona_ledger import Ledger
    return DaytonaBackend.from_settings(settings.sandbox, api_key_file=str(cfg.proposer_daytona_key_file),
                                        ledger=Ledger(cfg.proposer_ledger), host_env=host_env)


def extract_heldout(cfg, root):
    """The held out instructions as local Harbor task directories (AutoEnvScaling's own 13 gram check reads them)."""
    out = []
    for key, tar_path in (("tb21", cfg.heldout_tb21), ("swe", cfg.heldout_swe)):
        dest = Path(root) / key
        if not dest.is_dir():
            partial = Path(root) / f".{key}.partial"
            shutil.rmtree(partial, ignore_errors=True)
            partial.mkdir(parents=True)
            with tarfile.open(tar_path) as tar:
                for member in tar.getmembers():
                    parts = member.name.strip("/").split("/")
                    if member.isfile() and len(parts) == 2 and parts[1] == "instruction.md":
                        target = partial / parts[0] / "instruction.md"
                        target.parent.mkdir(parents=True, exist_ok=True)
                        target.write_bytes(tar.extractfile(member).read())
            partial.rename(dest)
        out.append(str(dest))
    return ",".join(out)


def load_settings(cfg, heldout_dirs):
    from autoenvscaling.config import Settings
    settings = Settings.load(cfg.aes_settings)
    sb = settings.sandbox
    problems = []
    if (sb.backend, sb.harbor_env) != (cfg.provider, cfg.provider):
        problems.append(f"sandbox.backend and sandbox.harbor_env are {cfg.provider} (the route's sandbox_provider)")
    if sb.proposer_timeout_s != cfg.episode_s:
        problems.append(f"sandbox.proposer_timeout_s is {cfg.episode_s}")
    if (settings.validation.reference_min_reward, settings.validation.empty_max_reward) != (1.0, 0.5):
        problems.append("validation keeps the reference 1.0 and empty 0.5 bars")
    if problems:
        raise ValueError("the AutoEnvScaling settings of the route: " + "; ".join(problems))
    settings.validation.heldout_dataset = heldout_dirs
    settings.calibration.max_revisions = cfg.max_revisions
    return settings


def _dispatch_prompt(original):
    def build_prompt(assignment, **kwargs):
        maker = PROMPT.get()
        if maker is None:
            return original(assignment, **kwargs)
        return maker(kwargs.get("skills") or [], kwargs.get("feedback"), kwargs.get("previous_task"),
                     bool(kwargs.get("web_tools")))
    build_prompt.d153 = True
    return build_prompt


def install_prompt():
    from autoenvscaling.proposer import episode as episode_mod
    if not getattr(episode_mod.build_prompt, "d153", False):
        episode_mod.build_prompt = _dispatch_prompt(episode_mod.build_prompt)


def episode_runner_class():
    from autoenvscaling.proposer import workspace as ws
    from autoenvscaling.proposer.episode import EpisodeRunner, seal_script, stage_script

    class D153EpisodeRunner(EpisodeRunner):
        """The fork's runner with the d153 assignment files (a parent and a direction only)."""

        d153_assignment = None

        async def _stage(self, sandbox, assignment, workspace_dir, feedback, previous_task_dir=None):
            lay = self.layout
            if workspace_dir.is_dir():
                await sandbox.upload_dir(workspace_dir, lay.workspace)
            await self._control(sandbox, stage_script(lay, copy_image_skills=self.skills_dir is None), "stage workspace")
            if self.skills_dir is not None:
                await sandbox.upload_dir(self.skills_dir, lay.ws(ws.SKILLS))
            if previous_task_dir is not None:
                name = ws.safe_name(Path(previous_task_dir).name)
                await sandbox.upload_dir(Path(previous_task_dir), lay.ws(ws.OUTPUT_TASKS, name))
            chain, revision, parent, direction = self.d153_assignment
            await sandbox.write_file(lay.ws(ws.ASSIGNMENT, "assignment.json"), json.dumps(
                prompt.assignment_json(chain, revision, parent, direction), indent=2).encode())
            await sandbox.write_file(lay.ws(ws.ASSIGNMENT, "ASSIGNMENT.md"),
                                     prompt.render_assignment(chain, revision, parent, direction).encode())
            if feedback:
                await sandbox.write_file(lay.ws(ws.FEEDBACK, "FEEDBACK.md"), feedback.encode())
            await sandbox.write_file(lay.ws("WORKSPACE.md"), f"# Workspace\n\n{prompt.WORKSPACE}".encode())
            await self._control(sandbox, seal_script(lay), "seal fixed inputs")

    return D153EpisodeRunner


def state_manifest(root, subs):
    """{relative path: sha256} of the regular files under root/<sub> for each sub."""
    out = {}
    root = Path(root)
    for sub in subs:
        base = root / sub
        if base.is_dir() and not base.is_symlink():
            for path in sorted(base.rglob("*")):
                if path.is_file() and not path.is_symlink():
                    out[path.relative_to(root).as_posix()] = tree.sha256_file(path)
    return out


def recover_state(live):
    """After a crash between the two renames of swap_state: put the last saved state back."""
    live = Path(live)
    if not live.exists():
        olds = sorted(live.parent.glob(f".{live.name}.old-*"), key=lambda p: p.stat().st_mtime)
        if olds:
            os.replace(olds[-1], live)
    for stale in live.parent.glob(f".{live.name}.*-*"):
        shutil.rmtree(stale, ignore_errors=True)


def swap_state(new, live):
    """Replace the directory live by new with renames only (no reader ever sees a half copied state)."""
    live = Path(live)
    old = live.with_name(f".{live.name}.old-{os.getpid()}-{os.urandom(4).hex()}")
    if live.exists():
        os.replace(live, old)
    os.replace(new, live)
    shutil.rmtree(old, ignore_errors=True)


def merge_state(live, episode_dir, base, subs):
    """Save one episode's memory/ and tools/ into the shared proposer state.

    Episodes of concurrent chains start from the same saved state, so the
    fork's ``save_persistent`` (replace the whole state by the episode's
    copy) would drop what another episode saved meanwhile. This keeps the
    files the episode added, changed or removed against ``base`` (the state
    it started from) and leaves the others as saved now; when two episodes
    changed the same file, the later save wins. The merged state is written
    to a fresh directory and swapped in (``swap_state``).
    """
    live, episode_dir = Path(live), Path(episode_dir)
    present = [sub for sub in subs if (episode_dir / sub).is_dir() and not (episode_dir / sub).is_symlink()]
    if not present:
        return
    new = live.with_name(f".{live.name}.new-{os.getpid()}-{os.urandom(4).hex()}")
    if live.is_dir():
        shutil.copytree(live, new, symlinks=True)
    else:
        new.mkdir(parents=True)
    current = state_manifest(live, subs) if live.is_dir() else {}
    episode = state_manifest(episode_dir, present)
    for rel, digest in episode.items():
        if base.get(rel) != digest:
            target = new / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.is_dir() and not target.is_symlink():
                shutil.rmtree(target)
            shutil.copy2(episode_dir / rel, target)
    for rel, digest in base.items():
        if rel.split("/", 1)[0] in present and rel not in episode and current.get(rel) == digest:
            (new / rel).unlink(missing_ok=True)
    swap_state(new, live)


class AesProposer:
    def __init__(self, cfg, settings, *, backend=None, harness="codex", runner_kwargs=None):
        install_prompt()
        self.cfg = cfg
        self.settings = settings
        self.backend = backend
        self.harness = harness
        self.runner_kwargs = dict(runner_kwargs or {})
        self.state_dir = Path(cfg.state_dir) / "proposer_state"
        recover_state(self.state_dir)
        # Up to max_concurrent_chains episodes read and save the one shared state (memory/ and tools/).
        self.state_lock = asyncio.Lock()

    async def run(self, *, chain_id, revision, parent, parent_dir, direction, previous_task_dir, feedback, out_dir):
        from autoenvscaling.proposer.workspace import PERSISTENT, ProposerWorkspace
        from autoenvscaling.tasks import HarborTask
        from autoenvscaling.trajectories.schema import Assignment
        out_dir = Path(out_dir)
        work = out_dir.parent / "workspace"
        exemplar = out_dir.parent / "parent" / parent
        shutil.rmtree(exemplar.parent, ignore_errors=True)
        shutil.copytree(parent_dir, exemplar)
        async with self.state_lock:
            state = self.state_dir if self.state_dir.is_dir() else None
            base = state_manifest(self.state_dir, PERSISTENT) if state else {}
            ProposerWorkspace.build(work, rollouts=[], environments=[HarborTask(exemplar)], state_dir=state)
        kwargs = dict(self.runner_kwargs)
        if "host_env" not in kwargs:
            kwargs["host_env"] = proposer_environment(self.cfg)
        if self.backend is None:
            self.backend = proposer_backend(self.cfg, self.settings, kwargs["host_env"])
        runner = episode_runner_class()(self.settings, backend=self.backend, **kwargs)
        runner.d153_assignment = (chain_id, revision, parent, direction)
        assignment = Assignment(assignment_id=f"{chain_id}-r{revision}", parent_task_id=parent, solver_pass_rate=0.0,
                                common_failure="", direction=direction, domain="terminal",
                                extra={"d153": "no solver feedback (decision 8)"})
        hours = self.settings.sandbox.proposer_timeout_s / 3600
        v = self.settings.validation

        def maker(skills, fb, previous, web_tools):
            return prompt.build_prompt(skills, chain_id, revision, parent, direction, hours=hours, feedback=fb,
                                       max_revisions=self.cfg.max_revisions, previous_task=previous,
                                       reference_min=v.reference_min_reward, empty_max=v.empty_max_reward,
                                       web_tools=web_tools)

        token = PROMPT.set(maker)
        try:
            trajectory = await runner.run(assignment, harness=self.harness, model=self.cfg.model, workspace_dir=work,
                                          out_dir=out_dir, feedback=feedback, revision=revision,
                                          previous_task_dir=previous_task_dir)
        except Exception as exc:  # noqa: BLE001  (sandbox and control plane failures are the route's)
            return EpisodeResult(None, {}, infra_error=f"{type(exc).__name__}: {exc}"[:500])
        finally:
            PROMPT.reset(token)
        async with self.state_lock:
            merge_state(self.state_dir, out_dir, base, PERSISTENT)
        usage = dict(trajectory.usage or {})
        task_dir = Path(trajectory.task_dir) if trajectory.task_dir else None
        detail = json.dumps({k: usage.get(k) for k in ("exit_code", "timed_out", "agent_time_s", "harness_error")})
        infra = None
        if task_dir is None and usage.get("harness_error"):
            infra = "the model route failed: " + str(usage["harness_error"])[:300]
        return EpisodeResult(task_dir, usage, infra_error=infra, detail=detail, trajectory_id=trajectory.trajectory_id)


def criteria_names(values, allowed=None):
    """Failed rubric criteria as Work and the proposer may see them: names of the pinned rubric only.

    At the fork commit the names come from the rubric's own criterion list, not
    from the reviewer's text (``validation/admission.py`` builds
    ``failed_criteria`` from the verdicts of the applied criteria); this keeps
    any other string out of Work's report and the proposer's feedback anyway.
    """
    out = []
    for value in values or []:
        if isinstance(value, str) and CRITERION.fullmatch(value) and (allowed is None or value in allowed) \
                and value not in out:
            out.append(value)
    return out[:40]


def _check(result, allowed=None):
    data = result.data or {}
    return Check(name=result.name, passed=bool(result.passed), detail=str(result.detail)[:2000],
                 skipped=bool(data.get("skipped")), infra_error=bool(data.get("infra_error")),
                 reward=data.get("reward") if isinstance(data.get("reward"), (int, float)) else None,
                 criteria=criteria_names(data.get("failed_criteria"), allowed))


class AesValidator:
    def __init__(self, cfg, settings, *, runner_factory=None, review=None):
        self.cfg = cfg
        self.settings = settings
        self.runner_factory = runner_factory
        self.review = review
        self._index = None
        self._criteria = False

    def criteria(self):
        """The applied rubric's criterion names (None when they cannot be read: the name pattern alone)."""
        if self._criteria is False:
            try:
                from autoenvscaling.validation.rubric import rubric_file_criteria
                self._criteria = frozenset(rubric_file_criteria(self.settings.validation.rubric))
            except Exception:  # noqa: BLE001
                self._criteria = None
        return self._criteria

    def heldout(self):
        if self._index is None:
            from autoenvscaling.validation.contamination import load_index
            v = self.settings.validation
            self._index = load_index(v.heldout_dataset, Path(self.cfg.state_dir) / "aes-contamination", n=v.ngram_n)
        return self._index

    def reviewer(self):
        from autoenvscaling.pipeline import ProposerSpec, reviewer_spec
        return reviewer_spec(self.settings, ProposerSpec(harness="codex", model=self.cfg.model))

    def runner(self, work_dir):
        if self.runner_factory is not None:
            return self.runner_factory(work_dir)
        from autoenvscaling.validation.harbor_runner import HarborRunner
        return HarborRunner.from_settings(Path(work_dir) / "jobs", self.settings)

    async def validate(self, task_dir, work_dir, *, reference_required):
        import dataclasses

        from autoenvscaling.results import BUILD, CONTAMINATION, EMPTY, REFERENCE, RUBRIC
        from autoenvscaling.tasks import HarborTask
        from autoenvscaling.validation.admission import validate
        settings = dataclasses.replace(self.settings, work_dir=Path(work_dir))
        task = HarborTask(Path(task_dir))
        validate_fn = self.review or validate
        if reference_required:
            report = await validate_fn(task, settings, reviewer=self.reviewer(), heldout=self.heldout(),
                                       runner=self.runner_factory(work_dir) if self.runner_factory else None)
            checks = [_check(c, self.criteria()) for c in report.checks]
        else:
            runner = self.runner(work_dir)
            from autoenvscaling.validation.harbor_runner import AgentSpec
            ref = await _one(runner, task.path, AgentSpec.reference(), "reference")
            checks = []
            if ref.infra_error:
                checks.append(Check(BUILD, False, ref.detail, infra_error=True))
                return Validation(checks)
            if ref.reward is None:
                checks.append(Check(BUILD, False, ref.detail or "no reward from the reference trial"))
                return Validation(checks)
            checks.append(Check(BUILD, True, "the image built and the environment started"))
            checks.append(Check(REFERENCE, True, "reported only: the source ships no working reference solution",
                                reward=ref.reward))
            emp = await _one(runner, task.path, AgentSpec.empty(), "empty")
            checks.append(Check(EMPTY, emp.reward is not None and emp.reward < settings.validation.empty_max_reward,
                                emp.detail, infra_error=emp.infra_error, reward=emp.reward))
            if not all(c.passed for c in checks):
                return Validation(checks)
            report = await validate_fn(task, settings, checks=(CONTAMINATION, RUBRIC), reviewer=self.reviewer(),
                                       heldout=self.heldout())
            checks += [_check(c, self.criteria()) for c in report.checks]
        reviewed = any(c.name == "rubric_review" and not c.skipped for c in checks)
        return Validation(checks, reviewed=reviewed)


async def _one(runner, task_path, agent, label):
    try:
        run = await runner.run(task_path, agent, n_attempts=1, label=label)
    except Exception as exc:  # noqa: BLE001
        return Trial(None, infra_error=True, detail=f"{type(exc).__name__}: {exc}"[:500])
    outcome = run.outcomes[0] if run.outcomes else None
    if outcome is None:
        return Trial(None, infra_error=True, detail="Harbor returned no trial")
    return Trial(outcome.reward, infra_error=bool(outcome.infra_error), detail=outcome.error_summary[:500])


def offline_copy(task_dir, dest, image=None):
    """A copy of the task whose task.toml runs the trial with no network at all, on ``image`` when given."""
    import tomli_w
    dest = Path(dest)
    shutil.rmtree(dest, ignore_errors=True)
    tree.copy_tree(task_dir, dest)
    path = dest / "task.toml"
    config = tomllib.loads(path.read_text()) if path.is_file() else {}
    environment = config.setdefault("environment", {})
    environment["network_mode"] = "no-network"
    if image is not None:
        environment["docker_image"] = image  # the pushed digest; Harbor runs it instead of building
    for key in ("allowed_hosts", "allow_internet"):
        environment.pop(key, None)
    for section in ("agent", "verifier"):
        if isinstance(config.get(section), dict):
            for key in ("network_mode", "allowed_hosts", "allow_internet"):
                config[section].pop(key, None)
    path.write_text(tomli_w.dumps(config))
    if image is not None:
        # Harbor names a trial's image (an E2B template, a Daytona snapshot) by the content hash of environment/
        # and hashes docker_image only when that directory is empty: with the Dockerfile left in place the
        # offline trials reused the image the validation built from it, not the pushed digest (measured on
        # E2B 2026-11-08, WP-v3-4 live checks). The pushed image already holds everything the directory had.
        env_dir = dest / "environment"
        shutil.rmtree(env_dir, ignore_errors=True)
        env_dir.mkdir()
    return dest


class AesOffline:
    def __init__(self, cfg, settings, *, runner_factory=None):
        self.validator = AesValidator(cfg, settings, runner_factory=runner_factory)

    async def verify(self, task_dir, work_dir, *, reference_required, image):
        from autoenvscaling.validation.harbor_runner import AgentSpec
        if not image or "@sha256:" not in image:
            raise ValueError("the offline trials run the pushed image by its digest")
        staged = offline_copy(task_dir, Path(work_dir) / "task", image=image)
        runner = self.validator.runner(work_dir)
        reference = await _one(runner, staged, AgentSpec.reference(), "offline-reference")
        empty = await _one(runner, staged, AgentSpec.empty(), "offline-empty")
        return Offline(reference, empty)


class DaytonaBuilder:
    """An unprivileged image builder in a Daytona (or, with sandbox_provider e2b, E2B) sandbox of the route's
    ADMISSION organization (INFERRED, not yet tried); the proposer organization's key never reaches it.

    Every RUN line of the environment's Dockerfile runs inside the builder's
    own filesystem (kaniko executes RUN steps in its container, where
    ``/kaniko`` is readable) with open internet, so the builder sandbox gets no
    credential at all: it runs ``image.builder_image`` (a daemonless builder
    with a shell) on the uploaded context with ``image.builder_argv`` (default
    ``DEFAULT_BUILDER_ARGV``: kaniko with ``--no-push --tar-path``), the route
    downloads ``{tar_path}`` to the operator host and ends the sandbox with the
    fork's stop cleanup, and ``image.push_command`` (``imaging.CommandPusher``)
    pushes the tarball from the operator host, whose credentials stay there,
    and names the pushed digest. The image gate then reads that digest back
    (imaging.GateAdmission), so a tarball changed in the sandbox can only
    change which image is checked, never skip the checks.
    """

    root = "/workspace"  # the builder sandbox's working directory

    def __init__(self, cfg, settings, *, backend=None, pusher=None):
        from .imaging import CommandPusher
        self.cfg = cfg
        self.settings = settings
        self.backend = backend
        self.argv = list(cfg.raw.get("image", {}).get("builder_argv") or DEFAULT_BUILDER_ARGV)
        self.pusher = pusher or CommandPusher(cfg.push_command, registry=cfg.registry, env_names=cfg.push_command_env,
                                              timeout_s=cfg.build_timeout_s)

    async def build(self, context_dir, dockerfile, repository, tag):
        from autoenvscaling.sandbox.base import SandboxSpec, get_backend
        backend = self.backend or get_backend(self.cfg.provider, self.settings.sandbox)
        spec = SandboxSpec(image=self.cfg.builder_image, cpu=4, memory_gib=8, disk_gib=10,
                           timeout_s=self.cfg.build_timeout_s + 600, workdir=self.root,
                           name=f"{self.cfg.run_id}-build-{tag[-24:]}".lower())
        local = Path(self.cfg.state_dir) / "builds" / tag  # operator side, outside the task tree
        shutil.rmtree(local, ignore_errors=True)
        try:
            return await self._build(backend, spec, local, context_dir, dockerfile, repository, tag)
        finally:
            shutil.rmtree(local, ignore_errors=True)

    async def _build(self, backend, spec, local, context_dir, dockerfile, repository, tag):
        from .imaging import BuiltImage, ImageInfraError, ImageRefused
        sandbox = await backend.create(spec)
        context, out = f"{self.root}/context", f"{self.root}/out"
        try:
            await sandbox.upload_dir(Path(context_dir), context)
            values = {"context": context, "dockerfile": f"{context}/{Path(dockerfile).name}",
                      "repository": f"{self.cfg.registry}/{repository}", "tag": tag, "tar_path": f"{out}/{BUILDER_TAR}"}
            await sandbox.exec("mkdir", "-p", out, timeout_s=60, workdir=self.root)
            result = await sandbox.exec(*[a.format(**values) for a in self.argv], timeout_s=self.cfg.build_timeout_s,
                                        workdir=self.root)
            if not result.ok:
                raise ImageRefused("build", f"the image build failed (exit {result.returncode})")
            await sandbox.download_dir(out, local)
        except (ImageRefused, ImageInfraError):
            raise
        except Exception as exc:  # noqa: BLE001
            raise ImageInfraError(f"the {self.cfg.provider} builder failed ({type(exc).__name__})") from None
        finally:
            try:
                await sandbox.terminate()
            except Exception:  # noqa: BLE001  (the ledger and the TTL still end it)
                pass
        tar_path = local / BUILDER_TAR
        if not tar_path.is_file() or tar_path.is_symlink():
            raise ImageInfraError("the builder wrote no image tarball")
        digest = await self.pusher.push(tar_path, repository, tag)
        return BuiltImage(self.cfg.registry, repository, tag, digest)


class DaytonaReaper:
    """The fork's stop cleanup over the route's two ledgers, each with its organization's key."""

    def __init__(self, cfg, settings):
        self.cfg = cfg
        self.settings = settings

    async def reap(self, run_id):
        from autoenvscaling.sandbox.daytona_backend import DaytonaBackend
        from autoenvscaling.sandbox.daytona_cli import reap
        from autoenvscaling.sandbox.daytona_ledger import Ledger
        stopped = unconfirmed = 0
        for key_file, ledger in ((self.cfg.daytona_key_file, self.cfg.ledger),
                                 (self.cfg.proposer_daytona_key_file, self.cfg.proposer_ledger)):
            if not Path(ledger).is_file():
                continue
            backend = DaytonaBackend.from_settings(self.settings.sandbox, api_key_file=str(key_file),
                                                   ledger=Ledger(ledger))
            try:
                out = await reap(backend, run=run_id, yes=True)
            finally:
                try:
                    await backend.aclose()
                except Exception:  # noqa: BLE001
                    pass
            stopped += len(out["deleted"]) + len(out["stopped"])
            unconfirmed += len(out["leftover"]) + len(out["failures"]) + len(out["unreadable"])
        return {"stopped": stopped, "unconfirmed": unconfirmed}


def e2b_teams(cfg):
    """(role, key, ledger) of the route's two E2B teams, for e2b_route.E2BReaper."""
    return [("admission", cfg.secret(cfg.key_file, "admission organization's e2b key"), cfg.ledger),
            ("proposer", cfg.secret(cfg.proposer_key_file, "proposer organization's e2b key"), cfg.proposer_ledger)]


def convert_tmax(archive, task, out_dir):
    """The tmax-zip converter: one task of Tmax's tasks.zip through the fork's baselines/tmax.py."""
    from autoenvscaling.baselines.tmax import convert
    if task is None:
        raise SourceRefused("task", "the archive holds many tasks; name one with task")
    extract = Path(out_dir) / "_extracted"
    with zipfile.ZipFile(archive) as zf:
        names = [n for n in zf.namelist() if n.startswith(task + "/")]
        if not any(n == f"{task}/task.json" for n in names):
            raise SourceRefused("task", "the archive has no task of that name")
        for name in names:
            tree.check_relpath(name.rstrip("/"))
            zf.extract(name, extract)
    try:
        convert(extract / task, Path(out_dir))
    except Exception as exc:  # noqa: BLE001  (a malformed source task)
        raise SourceRefused("convert", f"the converter refused the task ({type(exc).__name__})") from None
    shutil.rmtree(extract, ignore_errors=True)
    return Converted(Path(out_dir) / task, task, True, "tmax-zip")


def install_e2b_workdir():
    """Create the task's working directory in every E2B trial sandbox before Harbor runs in it.

    Harbor 0.23.0's E2B environment runs every command in the task's ``workdir`` but never creates
    it: a task that names a prebuilt ``docker_image`` and a ``workdir`` the image lacks fails its
    first command. Harbor's own rubric review wrapper (``harbor check``: ``python:3.13-slim`` with
    ``workdir = "/app"``) is such a task, so on E2B every rubric review failed as an
    infrastructure error (measured 2026-11-08, WP-v3-4 live checks). The route makes the
    directory right after the sandbox is created, as the Docker environment's image would.
    """
    import shlex

    from autoenvscaling.sandbox.harbor_e2b import AESE2BEnvironment
    if getattr(AESE2BEnvironment, "d153_workdir", False):
        return
    create = AESE2BEnvironment._create_sandbox

    async def _create_sandbox(self):
        await create(self)
        workdir = getattr(self.task_env_config, "workdir", None) or getattr(self, "_workdir", None)
        if self._sandbox is not None and workdir and workdir != "/":
            await self._sandbox.commands.run(f"mkdir -p {shlex.quote(str(workdir))}", cwd="/", user="root",
                                             timeout=60)

    AESE2BEnvironment._create_sandbox = _create_sandbox
    AESE2BEnvironment.d153_workdir = True


def build_ports(cfg):
    """The running service's ports, the AutoEnvScaling settings and the extra converters."""
    configure_environment(cfg)
    heldout_dirs = extract_heldout(cfg, Path(cfg.state_dir) / "heldout")
    settings = load_settings(cfg, heldout_dirs)
    settings.work_dir = Path(cfg.state_dir) / "aes-work"
    reaper = DaytonaReaper(cfg, settings)
    if cfg.provider == "e2b":
        import e2b

        from .e2b_route import E2BReaper, Ledger, install_admission_tags
        install_admission_tags(e2b, run_id=cfg.run_id, ledger=Ledger(cfg.ledger), extra_tags=cfg.sandbox_metadata)
        install_e2b_workdir()
        reaper = E2BReaper(e2b_teams(cfg), e2b)
    if cfg.builder in ("daytona", "e2b"):
        builder = DaytonaBuilder(cfg, settings)
    else:
        from .imaging import CommandBuilder
        builder = CommandBuilder(cfg.build_command, registry=cfg.registry, env_names=cfg.build_command_env,
                                 timeout_s=cfg.build_timeout_s)
    ports = SimpleNamespace(proposer=AesProposer(cfg, settings), validator=AesValidator(cfg, settings),
                            offline=AesOffline(cfg, settings), builder=builder, reaper=reaper)
    return ports, settings, {"tmax-zip": convert_tmax}
