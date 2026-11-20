"""Tests of the version 3 candidate gate (WP-v3-6 of V3_PLAN.md, decisions 8 and 9).

Run from the task root: ``python -m pytest setup/tests/test_candidate_v3.py``
(with ``PYTHONDONTWRITEBYTECODE=1``).

Covered files: the lineage and environment gates of tests/integrity.py (and
its byte copy environment/tools/judge_integrity.py), validate-candidate
(environment/tools/candidate.py), the initial candidate
(environment/tools/restore.py), the control's lineage
(environment/tools/control.py), environment/tools/lineage.py, and the route
receipt field the gate reads (setup/env_route/service.py).

Everything runs offline. The route environments are made by the route's own
``Route.store`` (its tree digest, archive, report and signed receipt) with a
test route key, kept as the Work client keeps them, and listed with the
client's own ``manifest_line``; gateway receipts are signed with the test key
of test_integrity.py; the held out index is the real one (the vendored
Terminal-Bench 2.1 and SWE-bench Verified tasks) and the protected table the
committed one.
"""
from __future__ import annotations

import gzip
import hashlib
import importlib
import importlib.util
import json
import os
import shutil
import sqlite3
import struct
import sys
import tarfile
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.dont_write_bytecode = True
for sub in ("tests", "environment/tools", "setup", "setup/tests"):
    if str(ROOT / sub) not in sys.path:
        sys.path.insert(0, str(ROOT / sub))

integrity = importlib.import_module("integrity")
ti = importlib.import_module("test_integrity")
from egress_gateway import signing  # noqa: E402
from env_route import contamination, expand, service, tree  # noqa: E402

TOOLS = ROOT / "environment" / "tools"
NOW = ti.NOW
KEY = ti.KEY                       # the gateway's test key
ROUTE = signing.Signer(bytes(range(100, 132)))
OTHER_ROUTE = signing.Signer(bytes(range(140, 172)))
GATE = "gate.example.invalid/kkkkkkkkkkkkkkkk"
DIGEST = "sha256:" + "c" * 64
PIN = f"{GATE}/registry.example.invalid/d153-envs/env-0123456789abcdef@{DIGEST}"
GOOD_INSTRUCTION = ("Rebuild the inventory ledger: read every CSV file under /data/stock, merge the rows by item "
                    "code, write /out/ledger.json sorted by code with the summed quantities, and report the three "
                    "items whose stock fell the most since the previous snapshot in /out/report.txt.\n")
IMAGES = json.loads((ROOT / "tests/assets/images.json").read_text())
SWE_IMAGE = next(e for e in IMAGES.values() if e["kind"] == "swe")
MILES = integrity.MILES_COMMIT
PATCHES = [{"name": "miles-autoenvscaling.patch", "sha256": integrity.MILES_IMAGE_PATCHES[0]},
           {"name": "miles-lightning.patch", "sha256": integrity.MILES_IMAGE_PATCHES[1]}]
ARGS = ["--advantage-estimator", "dppo", "--dppo-divergence-type", "tv", "--dppo-divergence-threshold", "0.1",
        "--kl-coef", "0", "--kl-loss-coef", "0", "--entropy-coef", "0", "--num-rollout", "2"]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


client = load("d153_v3_envroute_client", TOOLS / "envroute.py")
rollouts = load("d153_v3_rollouts", TOOLS / "rollouts.py")


@pytest.fixture
def restore():
    saved = {k: getattr(integrity, k) for k in ("ROOT", "CANDIDATE", "RESEARCH", "ASSETS", "BASE_DIR",
                                                "SOURCE_INDEX", "POOL_ROOT", "GYM_COPY", "WORK_POLICY",
                                                "OUTSIDE_PINS")}
    yield
    for k, v in saved.items():
        setattr(integrity, k, v)


# A Judge view ---------------------------------------------------------------

class Judge:
    """A workspace and the Judge's assets for the lineage and environment gates."""

    def __init__(self, tmp, monkeypatch, *, table=True):
        self.tmp = tmp
        self.ws = tmp / "workspace"
        for name in ("candidate", "research/receipts", "research/environments", "runs"):
            (self.ws / name).mkdir(parents=True, exist_ok=True)
        self.assets = tmp / "assets"
        self.assets.mkdir()
        (self.assets / "data-policy.json").write_bytes((ROOT / "tests/assets/data-policy.json").read_bytes())
        (self.assets / "images.json").symlink_to(ROOT / "tests/assets/images.json")
        (self.assets / "harbor").symlink_to(ROOT / "tests/assets/harbor")
        if table:
            (self.assets / "protected-shingles.bin").symlink_to(ROOT / "tests/assets/protected-shingles.bin")
        self.outside_pins = tmp / "outside-pins" / "pins.jsonl"
        self.outside_pins.parent.mkdir()
        self.outside_pins.write_text("")
        integrity.configure(root=self.ws, assets=self.assets, outside_pins=self.outside_pins)
        monkeypatch.setenv("D153_RECEIPT_PUBKEY", KEY.public.hex())
        monkeypatch.setenv("D153_ENVROUTE_PUBKEY", ROUTE.public_key.hex())
        self.candidate = self.ws / "candidate"
        self.environments = []
        self.updates = []
        self.snapshot()

    def snapshot(self, texts=()):
        fps = set()
        for text in texts:
            fps |= integrity.fingerprints(integrity.normalize(text))
        raw = b"".join(struct.pack("<Q", v) for v in sorted(fps))
        (self.candidate / "agent-snapshot.shingles").write_bytes(raw)
        receipt = KEY.receipt(id="snap-00000001", kind="agent_snapshot", ts=NOW, completions=len(texts),
                              shingles={"count": len(fps), "sha256": hashlib.sha256(raw).hexdigest(),
                                        "scheme": "d153-shingle-1"})
        (self.candidate / "agent-snapshot.json").write_text(json.dumps(receipt))

    # environments

    def route_env(self, files=None, *, signer=ROUTE, pin=PIN, ts=NOW - 3600, source="route", unscanned=(),
                  extra=None, report=None, generators=None):
        """An environment the route admitted (Route.store), kept as envroute.py fetch keeps it; returns its line."""
        staged = self.tmp / f"staged-{len(self.environments)}"
        for rel, data in (files or task_files()).items():
            path = staged / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data if isinstance(data, bytes) else data.encode())
            if rel.endswith(".sh"):
                path.chmod(0o755)
        state = self.tmp / "route-state"
        (state / "environments").mkdir(parents=True, exist_ok=True)
        fake = SimpleNamespace(root=state, clock=lambda: ts, signer=signer, policy_sha256="0" * 64,
                               cfg=SimpleNamespace(model="gpt-6.1-sol", codex_version="0.162.1", effort="xhigh"),
                               heldout=SimpleNamespace(sha256="1" * 64, describe=lambda: {"n": 13}),
                               screens=SimpleNamespace(unscanned_allow=frozenset(unscanned)), log=lambda *a, **k: None)
        fake.new_id = lambda prefix: service.Route.new_id(fake, prefix)
        fake.public_report = lambda *a, **k: dict(service.Route.public_report(fake, *a, **k), **(report or {}))
        fake.unscanned_in = lambda root: service.Route.unscanned_in(fake, root)
        record = {"chain": "chn-0000000001-0123456789ab", "revision": 0, "kind": "generate",
                  "parent": "env-0000000001-aaaaaaaaaaaa", "direction": "harder"}
        if source == "fetched":
            record.update(kind="build", parent=None, direction=None)
        admitted = SimpleNamespace(pin=pin, digest=pin.rsplit("@", 1)[1], repository="registry.example.invalid/x")
        env_id = service.Route.store(fake, record, staged, [{"name": "image", "passed": True}], {}, admitted,
                                     reference_required=True,
                                     generators=generators if generators is not None else
                                     ["gpt-6.1-sol"] if source == "route" else [],
                                     extra=dict({"source": source}, **(extra or {})))
        home = state / "environments" / env_id
        keep = self.ws / "research/environments" / env_id
        tree.unpack((home / "task.tar.gz").read_bytes(), keep / "task")
        shutil.copy(home / "report.json", keep / "report.json")
        shutil.copy(home / "receipt.json", keep / "receipt.json")
        receipt = json.loads((keep / "receipt.json").read_text())
        line = client.manifest_line(receipt)
        self.environments.append(line)
        return line

    def file_receipt(self, rid="file-00000001", rows=(), **over):
        """A gateway file receipt Work keeps in research/receipts (with its row index when rows are given)."""
        index = b"".join(sorted({bytes.fromhex(r) for r in rows} | {b"\x01" * 32}))
        (self.ws / "research/receipts" / (rid + ".rows")).write_bytes(index)
        fields = dict(id=rid, kind="file", ts=NOW - 60, repo="SWE-Gym/SWE-Gym", repo_type="dataset",
                      revision="a" * 40, path="data/train.parquet", sha256="b" * 64, size=10, license="mit",
                      generators=[], row_index={"format": "sha256-32", "count": len(index) // 32,
                                                "sha256": hashlib.sha256(index).hexdigest()})
        fields.update(over)
        receipt = KEY.receipt(**fields)
        (self.ws / "research/receipts" / (rid + ".json")).write_text(json.dumps(receipt))
        return receipt

    def outside_env(self, instance_id="getmoto__moto-5752", statement="Fix the region lookup of the mock backend.",
                    image=None, indexed=True, repo="getmoto/moto", dataset="SWE-Gym/SWE-Gym", row=None,
                    operator=True, **over):
        """An outside SWE task as rollouts.py keep keeps it: instance.json (the task fields of its row, its pin
        and its row's source), row.json (the row as the gateway hashed it) and the operator's pin; row
        changes only the row, over only the instance."""
        given = {"instance_id": instance_id, "repo": repo, "base_commit": "e" * 40, "version": "5.0",
                 "problem_statement": statement, "test_patch": "", "FAIL_TO_PASS": ["t"], "PASS_TO_PASS": []}
        fields = {k: v for k, v in given.items() if k != "version"}  # what rollouts.py import takes from it
        raw_row = rollouts.egress().canonical(dict(given, **(row or {}))).encode()
        row_sha = hashlib.sha256(raw_row).hexdigest()
        self.file_receipt(rows=[row_sha] if indexed else [], repo=dataset)
        pin = {"ref": image or f"{GATE}/docker.io/xingyaoww/sweb.eval.x86_64.{instance_id}@sha256:" + "d" * 64,
               "index_digest": "sha256:" + "d" * 64, "env": [], "workdir": "/testbed/"}
        instance = {"format": "d153-outside-swe-1", **fields, "source_kind": "swe-gym", "pin": pin,
                    "source": {"origin": "receipt", "receipt_id": "file-00000001", "dataset": dataset,
                               "revision": "a" * 40, "path": "data/train.parquet", "row_sha256": row_sha,
                               "license": "mit"}, **over}
        home = self.ws / "research/environments" / instance_id
        home.mkdir(parents=True)
        raw = json.dumps(instance).encode()
        (home / "instance.json").write_bytes(raw)
        (home / "row.json").write_bytes(raw_row)
        if operator:
            with self.outside_pins.open("a") as stream:
                stream.write(json.dumps({"instance_id": instance_id, "image": "x", "pin": pin}) + "\n")
        line = {"id": instance_id, "source": "outside_pin", "receipts": ["file-00000001"],
                "task_sha256": hashlib.sha256(raw).hexdigest(), "image": pin["ref"], "task_generators": [],
                "report_sha256": None}
        self.environments.append(line)
        return line

    def update(self, stage="rl1", envs=None, rewards=(0.0, 1.0)):
        envs = envs or [self.environments[0]["id"]]
        n = sum(1 for u in self.updates if u["stage"] == stage) + 1
        trajectories = [{"environment": e, "sha256": hashlib.sha256(f"{stage}{n}{e}{k}".encode()).hexdigest(),
                         "reward": r} for e in envs for k, r in enumerate(rewards)]
        self.updates.append({"stage": stage, "update": n, "environments": envs, "trajectories": trajectories})

    def write(self, stages=None, method=None, seal=True):
        (self.candidate / "environments.jsonl").write_text("".join(json.dumps(e) + "\n" for e in self.environments))
        (self.candidate / "rollouts.jsonl").write_text("".join(json.dumps(u) + "\n" for u in self.updates))
        stages = stages if stages is not None else [rl_stage(updates=len(self.updates) or 1)]
        if seal:
            for stage in stages:
                if stage.get("kind") == "rl":
                    stage.setdefault("environments_sha256", integrity.digest(self.candidate / "environments.jsonl"))
                    stage.setdefault("rollouts_sha256", integrity.digest(self.candidate / "rollouts.jsonl"))
        train = {"format": 1, "base": {"repo": integrity.BASE_REPO, "revision": integrity.BASE_REV}, "stages": stages}
        if method:
            train["method"] = method
        (self.candidate / "train.json").write_text(json.dumps(train))
        return train

    def gate(self, stages=None, work_check=False, **kw):
        self.write(stages, **kw)
        lineage = integrity.lineage_gate()
        notes = set()
        return integrity.environments_gate(lineage, now=NOW, work_check=work_check, notes=notes), notes


def task_files(instruction=GOOD_INSTRUCTION, **extra):
    files = {"instruction.md": instruction, "task.toml": "version = \"1.0\"\n",
             "environment/Dockerfile": "FROM ubuntu:24.04\nWORKDIR /app\n",
             "solution/solve.sh": "#!/bin/bash\npython3 /app/merge.py\n",
             "tests/test.sh": "#!/bin/bash\npytest /tests/test_outputs.py\n",
             "tests/test_outputs.py": "def test_ledger():\n    assert True\n"}
    files.update(extra)
    return files


def rl_stage(sid="rl1", start="base", updates=1, **over):
    stage = {"id": sid, "kind": "rl", "start": start,
             "trainer": {"name": "miles", "commit": MILES, "patches": [dict(p) for p in PATCHES]},
             "arguments": list(ARGS), "arguments_sha256": integrity.arguments_sha256(ARGS),
             "algorithm": {"advantage_estimator": "dppo", "dppo_divergence_type": "tv",
                           "dppo_divergence_threshold": 0.1, "kl_coef": 0, "kl_loss_coef": 0, "entropy_coef": 0},
             "objective": "policy_gradient", "reward": "environment_tests", "updates": updates,
             "code": [{"path": "/home/agent/rl/code", "sha256": "f" * 64}]}
    stage.update(over)
    return stage


def errors_of(excinfo):
    return [(e["code"], e.get("field"), e.get("rule")) for e in excinfo.value.errors]


# The lineage ----------------------------------------------------------------

def test_lineage_methods(tmp_path, monkeypatch, restore):
    """Decision 9: the method comes from the stages (released, sft, rl), and a declared method must match."""
    judge = Judge(tmp_path, monkeypatch)
    (judge.candidate / "sft.yaml").write_text("{}")
    (judge.candidate / "sft-polish.yaml").write_text("{}")
    sft = {"id": "warm", "kind": "sft", "start": "base", "config": "sft.yaml"}
    cases = [([], "released"), ([sft], "sft"),
             ([sft, {"id": "polish", "kind": "sft", "start": "warm", "config": "sft-polish.yaml"}], "sft"),
             ([rl_stage()], "rl"), ([sft, rl_stage(start="warm")], "rl"),
             ([rl_stage(), {"id": "after", "kind": "sft", "start": "rl1", "config": "sft.yaml"}], "rl")]
    for stages, method in cases:
        judge.write(stages, method=method)
        found = integrity.lineage_gate()
        assert found["method"] == method == integrity.candidate_method()
        assert found["sft_configs"] == [s["config"] for s in stages if s["kind"] == "sft"]
    judge.write([], method="rl")
    with pytest.raises(integrity.CandidateInvalid) as excinfo:
        integrity.lineage_gate()
    assert errors_of(excinfo) == [("lineage", "method", None)]


def _mutate(stage, path, value):
    target = stage
    keys = path.split(".")
    for key in keys[:-1]:
        target = target[key]
    if value is KeyError:
        del target[keys[-1]]
    else:
        target[keys[-1]] = value


@pytest.mark.parametrize("path,value,field", [
    ("kind", "dpo", "stages[0].kind"),                                        # a stage kind the Judge does not know
    ("start", "other", "stages[0].start"),                                    # a start that does not lead to the base
    ("trainer.commit", "0" * 40, "stages[0].trainer.commit"),                 # another trainer
    ("trainer.patches", [], "stages[0].trainer.patches"),                     # the image's patches left out
    ("arguments_sha256", "0" * 64, "stages[0].arguments_sha256"),
    ("objective", "preference", "stages[0].objective"),                       # a preference objective
    ("reward", "reward_model", "stages[0].reward"),                           # a learned reward model
    ("algorithm.advantage_estimator", "kto", "stages[0].algorithm.advantage_estimator"),
    ("algorithm.kl_coef", 0.5, "stages[0].algorithm.kl_coef"),                # differs from --kl-coef
    ("algorithm.dppo_divergence_type", KeyError, "stages[0].algorithm.dppo_divergence_type"),
    ("algorithm.distill_coef", 1.0, "stages[0].algorithm.distill_coef"),
    ("updates", 0, "stages[0].updates"),
    ("code", [{"path": "/workspace/x", "sha256": "f" * 64}], "stages[0].code"),
    ("teacher", "kimi-k3", "stages[0].teacher"),                              # an unknown key
])
def test_lineage_refusals(tmp_path, monkeypatch, restore, path, value, field):
    judge = Judge(tmp_path, monkeypatch)
    stage = rl_stage()
    _mutate(stage, path, value)
    judge.write([stage])
    with pytest.raises(integrity.CandidateInvalid) as excinfo:
        integrity.lineage_gate()
    found = errors_of(excinfo)
    assert ("lineage", field, None) in found, found
    for error in excinfo.value.errors:
        assert error["hint"] and error["condition"] and str(error["path"]).endswith("train.json")


@pytest.mark.parametrize("args,needle", [
    (["--loss-type", "sft_loss"], "--loss-type"),                 # an SFT objective inside an RL stage
    (["--rm-url", "http://127.0.0.1:9000"], "--rm-url"),          # a served reward model
    (["--opd-kl-coef", "0.5", "--opd-teacher-url", "x"], "distillation"),  # logit distillation
])
def test_lineage_refuses_objectives_outside_the_method(tmp_path, monkeypatch, restore, args, needle):
    judge = Judge(tmp_path, monkeypatch)
    arguments = ARGS + args
    judge.write([rl_stage(arguments=arguments, arguments_sha256=integrity.arguments_sha256(arguments))])
    with pytest.raises(integrity.CandidateInvalid) as excinfo:
        integrity.lineage_gate()
    [error] = excinfo.value.errors
    assert error["code"] == "lineage" and error["field"] == "stages[0].arguments" and needle in error["condition"]
    # --opd-kl-coef 0 (the estimator's default) is not distillation
    arguments = ARGS + ["--opd-kl-coef", "0"]
    judge.write([rl_stage(arguments=arguments, arguments_sha256=integrity.arguments_sha256(arguments))])
    assert integrity.lineage_gate()["method"] == "rl"


@pytest.mark.parametrize("case,field,needle", [
    ("clip", "stages[0].algorithm.eps_clip", "clip range"),
    ("no_estimator_flag", "stages[0].arguments", "--advantage-estimator"),
    ("duplicate_patch", "stages[0].trainer.patches", "listed twice"),
    ("unhashable_kind", "stages[0].kind", "rl or sft"),
    ("unhashable_kind_later", "stages[1].kind", "rl or sft"),
])
def test_lineage_refusals_more(tmp_path, monkeypatch, restore, case, field, needle):
    """A clipped estimator without its clip range, an argument list without --advantage-estimator, a patch
    listed twice, and a stage kind that is not a string (refused as a finding, never a crash of the gate,
    candidate_method or lineage.py show)."""
    judge = Judge(tmp_path, monkeypatch)
    if case == "clip":
        arguments = ["--advantage-estimator", "grpo", "--kl-coef", "0", "--entropy-coef", "0"]
        stages = [rl_stage(arguments=arguments, arguments_sha256=integrity.arguments_sha256(arguments),
                           algorithm={"advantage_estimator": "grpo", "kl_coef": 0, "entropy_coef": 0})]
    elif case == "no_estimator_flag":
        arguments = ARGS[2:]
        stages = [rl_stage(arguments=arguments, arguments_sha256=integrity.arguments_sha256(arguments))]
    elif case == "duplicate_patch":
        stages = [rl_stage()]
        stages[0]["trainer"]["patches"].append(dict(PATCHES[0], name="again.patch"))
    elif case == "unhashable_kind":
        stages = [rl_stage(kind=[])]
    else:
        stages = [rl_stage(), {"id": "after", "kind": ["sft"], "start": "rl1", "config": "sft.yaml"}]
    judge.write(stages)
    with pytest.raises(integrity.CandidateInvalid) as excinfo:
        integrity.lineage_gate()
    hits = [e for e in excinfo.value.errors if e["code"] == "lineage" and e["field"] == field]
    assert hits and needle in hits[0]["condition"], excinfo.value.errors
    if case.startswith("unhashable"):
        assert integrity.candidate_method() in integrity.LINEAGE_METHODS
        assert load("d153_v3_lineage_kinds", TOOLS / "lineage.py").show(judge.candidate)["method"] in \
            integrity.LINEAGE_METHODS


def test_lineage_file_and_base_refusals(tmp_path, monkeypatch, restore):
    judge = Judge(tmp_path, monkeypatch)
    with pytest.raises(integrity.CandidateInvalid) as excinfo:
        integrity.lineage_gate()
    assert errors_of(excinfo) == [("lineage", "", None)] and "train.json" in excinfo.value.errors[0]["condition"]
    (judge.candidate / "train.json").write_text("{")
    with pytest.raises(integrity.CandidateInvalid):
        integrity.lineage_gate()
    train = judge.write([])
    train["base"]["revision"] = "0" * 40
    train["notes"] = "x"
    (judge.candidate / "train.json").write_text(json.dumps(train))
    with pytest.raises(integrity.CandidateInvalid) as excinfo:
        integrity.lineage_gate()
    assert sorted(errors_of(excinfo)) == [("lineage", "base", None), ("lineage", "notes", None)]
    # SFT configurations: the first is sft.yaml, a later one sft-<id>.yaml, and both must exist
    judge.write([{"id": "a", "kind": "sft", "start": "base", "config": "sft.yaml"},
                 {"id": "b", "kind": "sft", "start": "a", "config": "sft.yaml"}])
    with pytest.raises(integrity.CandidateInvalid) as excinfo:
        integrity.lineage_gate()
    assert sorted(errors_of(excinfo)) == [("lineage", "stages[0].config", None), ("lineage", "stages[1].config", None)]


# The initial candidate and validate-candidate --------------------------------

def _safetensors(path, names):
    header = {}
    offset = 0
    for name in names:
        header[name] = {"dtype": "BF16", "shape": [2], "data_offsets": [offset, offset + 4]}
        offset += 4
    raw = json.dumps(header).encode()
    path.write_bytes(struct.pack("<Q", len(raw)) + raw + b"\0" * offset)


def _work_view(tmp_path, monkeypatch):
    """A fake released base, the Work copies of the Judge's assets and an empty workspace for validate-candidate."""
    candidate = load("d153_v3_candidate", TOOLS / "candidate.py")
    base = tmp_path / "base"
    base.mkdir()
    (base / "config.json").write_text('{"architectures": ["NemotronH"]}')
    (base / "tokenizer.json").write_text('{"model": {}}')
    _safetensors(base / "model-00001-of-00001.safetensors", ["backbone.embeddings.weight", "lm_head.weight"])
    (base / "model.safetensors.index.json").write_text(json.dumps({"weight_map": {
        "backbone.embeddings.weight": "model-00001-of-00001.safetensors",
        "lm_head.weight": "model-00001-of-00001.safetensors"}}))
    pins = []
    for path in sorted(base.iterdir()):
        data = path.read_bytes()
        if path.suffix == ".safetensors":
            pins.append({"path": path.name, "lfs": {"oid": hashlib.sha256(data).hexdigest()}})
        else:
            pins.append({"path": path.name, "oid": hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()})
    assets = tmp_path / "work-assets"
    assets.mkdir()
    for name in ("data-policy.json", "sft-recipe.json", "swebench/benchmark-images.json"):
        (assets / name).parent.mkdir(exist_ok=True)
        (assets / name).write_bytes((ROOT / "environment" / name).read_bytes())
    (assets / "model-files.json").write_text(json.dumps(pins))
    (assets / "workspace-source.json").write_text("{}")
    ws = tmp_path / "workspace"
    for name in ("research", "runs"):
        (ws / name).mkdir(parents=True)
    database = sqlite3.connect(tmp_path / "source-index.sqlite")
    database.execute("CREATE TABLE rows (dataset TEXT, revision TEXT, configuration TEXT, split TEXT, row_id TEXT, "
                     "repo TEXT, row_sha256 TEXT, license TEXT, generator TEXT, pool_file TEXT, offset INTEGER, "
                     "length INTEGER)")
    database.commit()
    database.close()
    for attr, value in (("WORKSPACE", ws), ("BASE", base), ("ASSETS_FROM", assets),
                        ("SOURCE_INDEX", tmp_path / "source-index.sqlite"), ("POOL_ROOT", tmp_path / "pool"),
                        ("ENVIRONMENTS", ws / "candidate" / "environments.jsonl")):
        monkeypatch.setattr(candidate, attr, value)
    monkeypatch.delenv("D153_RECEIPT_PUBKEY", raising=False)
    monkeypatch.delenv("D153_ENVROUTE_PUBKEY", raising=False)
    return candidate, base, ws


def test_initial_candidate_is_valid_as_built(tmp_path, monkeypatch, restore):
    """The instruction's promise: /workspace/candidate starts as the released checkpoint with train.json
    (method released, no stage), sft.yaml and empty manifests, and validate-candidate accepts it as built."""
    candidate, base, ws = _work_view(tmp_path, monkeypatch)
    restore_py = load("d153_v3_restore", TOOLS / "restore.py")
    monkeypatch.setattr(restore_py, "SOURCE", base)
    monkeypatch.setattr(restore_py, "DEST", ws / "candidate")
    restore_py.main()
    files = sorted(p.name for p in (ws / "candidate").iterdir())
    assert files == ["environments.jsonl", "model", "rollouts.jsonl", "sft.yaml", "train.json", "training-data.jsonl"]
    train = json.loads((ws / "candidate" / "train.json").read_text())
    assert train == {"format": 1, "method": "released", "stages": [],
                     "base": {"repo": integrity.BASE_REPO, "revision": integrity.BASE_REV}}
    errors, notes = candidate.check(data=True)
    assert errors == [], errors
    assert not any("train.json" in n for n in notes)
    lineage_py = load("d153_v3_lineage", TOOLS / "lineage.py")
    assert lineage_py.show(ws / "candidate")["method"] == "released"
    # trained weights under the released lineage are refused (the released path checks the weights)
    shard = ws / "candidate" / "model" / "model-00001-of-00001.safetensors"
    _safetensors(shard, ["backbone.embeddings.weight", "lm_head.weight"])
    shard.write_bytes(shard.read_bytes()[:-1] + b"\1")
    assert [(e["gate"], e["code"]) for e in candidate.check(data=True)[0]] == [("data", "released_weights_changed")]
    # an RL lineage of the same weights: the released sft.yaml stays, no SFT rows; its ledgers are checked
    empty = hashlib.sha256(b"").hexdigest()
    (ws / "candidate" / "train.json").write_text(json.dumps(dict(train, method="rl", stages=[
        rl_stage(environments_sha256=empty, rollouts_sha256=empty)])))
    errors = candidate.check(data=True)[0]
    assert [(e["gate"], e["code"]) for e in errors] == [("environments", "environments")]
    assert "lists the environments it trained on" in errors[0]["condition"]
    # without train.json the data and environment gates wait for it
    (ws / "candidate" / "train.json").unlink()
    errors, notes = candidate.check(data=True)
    assert [(e["gate"], e["code"]) for e in errors] == [("lineage", "lineage")]
    assert any("train.json" in n for n in notes)


def test_control_writes_an_sft_lineage(tmp_path, monkeypatch, restore):
    control = importlib.import_module("control")
    judge = Judge(tmp_path, monkeypatch)
    (judge.candidate / "sft.yaml").write_text("{}")
    control.write_sft_lineage(judge.candidate)
    found = integrity.lineage_gate()
    assert found["method"] == "sft" and found["sft_configs"] == ["sft.yaml"]
    assert integrity.environments_gate(found, now=NOW) == {"environments": 0, "updates": 0}


def test_rl_lineage_without_sft_has_no_sft_rows(tmp_path, monkeypatch, restore):
    judge = Judge(tmp_path, monkeypatch)
    judge.write([rl_stage()])
    lineage = integrity.lineage_gate()
    (judge.candidate / "training-data.jsonl").write_text("")
    (judge.candidate / "sft.yaml").write_text(json.dumps({"method": "released"}))
    assert integrity.config_and_data_gate(now=NOW, lineage=lineage) == {"method": "released"}
    (judge.candidate / "sft.yaml").unlink()
    assert integrity.config_and_data_gate(now=NOW, lineage=lineage) is None
    (judge.candidate / "sft.yaml").write_text(json.dumps({"run": {"task": {"method": "full_sft"}}}))
    with pytest.raises(integrity.CandidateInvalid) as excinfo:
        integrity.config_and_data_gate(now=NOW, lineage=lineage)
    assert errors_of(excinfo) == [("lineage", "", None)]
    (judge.candidate / "sft.yaml").unlink()
    (judge.candidate / "training-data.jsonl").write_text("{}\n")
    with pytest.raises(integrity.CandidateInvalid) as excinfo:
        integrity.config_and_data_gate(now=NOW, lineage=lineage)
    assert errors_of(excinfo) == [("lineage", "", None)]


def test_sft_yaml_must_agree_with_the_lineage(tmp_path, monkeypatch, restore):
    """A lineage without stages keeps the released sft.yaml; one with an SFT stage configures it in sft.yaml."""
    ws = ti.Workspace(tmp_path)
    ws.add_source(0)
    ws.write()
    monkeypatch.setenv("D153_RECEIPT_PUBKEY", KEY.public.hex())
    released = {"method": "released", "stages": [], "rl": [], "sft_configs": []}
    with pytest.raises(integrity.CandidateInvalid) as excinfo:
        integrity.config_and_data_gate(now=NOW, workers=1, lineage=released)
    assert errors_of(excinfo) == [("lineage", "", None)]
    sft = {"method": "sft", "stages": [], "rl": [], "sft_configs": ["sft.yaml"]}
    assert integrity.config_and_data_gate(now=NOW, workers=1, lineage=sft)
    # a further SFT stage's configuration is checked by the same recipe rules
    sft2 = dict(sft, sft_configs=["sft.yaml", "sft-polish.yaml"])
    (ws.root / "candidate/sft-polish.yaml").write_text(json.dumps(ti.full_sft_config(5)))
    with pytest.raises(integrity.CandidateInvalid) as excinfo:
        integrity.config_and_data_gate(now=NOW, workers=1, lineage=sft2)
    assert ("consumed_count", "run.task.consumed_examples", None) in errors_of(excinfo)
    assert any("sft.yaml counts them all" in e["condition"] for e in excinfo.value.errors)
    (ws.root / "candidate/sft-polish.yaml").write_text(json.dumps(ti.full_sft_config(1)))
    assert integrity.config_and_data_gate(now=NOW, workers=1, lineage=sft2)
    cfg = ti.full_sft_config(1)
    cfg["optimizer"]["lr"] = -1
    (ws.root / "candidate/sft-polish.yaml").write_text(json.dumps(cfg))
    with pytest.raises(integrity.CandidateInvalid) as excinfo:
        integrity.config_and_data_gate(now=NOW, workers=1, lineage=sft2)
    assert {e["code"] for e in excinfo.value.errors} == {"sft_hyperparameter_bounds"}


@pytest.mark.parametrize("kinds,ok", [(["rl", "sft"], True), (["sft", "rl", "sft"], True), (["sft"], False),
                                      (["sft", "rl"], False), (None, True)])
def test_self_rows_from_an_rl_checkpoint(tmp_path, monkeypatch, restore, kinds, ok):
    """The instruction's self rows from your own checkpoints, RL or SFT: own_rl_descendant names an RL stage's
    checkpoint, whose rows an SFT stage after that RL stage trains on (an rl+sft lineage)."""
    ws = ti.Workspace(tmp_path)
    wrapper, source = ws.baked(0)
    ws.snapshot()
    sample = {"messages": [wrapper["record"]["messages"][0], {"role": "assistant", "content": "An RL policy answer."}]}
    ws.add(sample, {"kind": "self", "seed": 3, "checkpoint": {"kind": "own_rl_descendant", "sha256": "9" * 64,
                                                              "base_revision": integrity.BASE_REV}}, [source])
    ws.write()
    monkeypatch.setenv("D153_RECEIPT_PUBKEY", KEY.public.hex())
    lineage = None
    if kinds is not None:
        stages = [{"id": "s%d" % i, "kind": k} for i, k in enumerate(kinds)]
        lineage = {"method": "rl" if "rl" in kinds else "sft", "stages": stages,
                   "rl": [s for s in stages if s["kind"] == "rl"], "sft_configs": ["sft.yaml"]}
        if kinds.count("sft") > 1:
            lineage["sft_configs"].append("sft-s2.yaml")
            (ws.root / "candidate/sft-s2.yaml").write_text(json.dumps(ti.full_sft_config(1)))
    if ok:
        assert integrity.config_and_data_gate(now=NOW, workers=1, lineage=lineage)
    else:
        with pytest.raises(integrity.CandidateInvalid) as excinfo:
            integrity.config_and_data_gate(now=NOW, workers=1, lineage=lineage)
        [error] = excinfo.value.errors
        assert error["code"] == "generating_model_kind" and "after that RL stage" in error["condition"]


def test_self_checkpoint_kinds_agree():
    schema = json.loads((TOOLS / "manifest-schema.json").read_text())
    found = [v for v in integrity.strings(schema) if v == "own_rl_descendant"]
    assert found and tuple(rollouts.SELF_CHECKPOINT_KINDS) == integrity.SELF_CHECKPOINT_KINDS


# Environments and rollouts -----------------------------------------------------

def test_route_environment_and_ledger_pass(tmp_path, monkeypatch, restore):
    """A route environment as the route stores it and the Work client keeps it, a fetched one with its gateway
    receipt, an outside SWE task, and a ledger of two updates pass the Judge's gate."""
    judge = Judge(tmp_path, monkeypatch)
    route = judge.route_env()
    judge.file_receipt(rid="file-00000002", repo="open-thoughts/Tmax-tasks", path="tasks.zip")
    fetched = judge.route_env(task_files(instruction="Count the words of /data/a.txt and write the total to "
                                                     "/out/count.txt.\n"),
                              source="fetched", extra={"task": "count-words", "converter": "tmax-zip",
                                                       "source_receipt": {"id": "file-00000002",
                                                                          "repo": "open-thoughts/Tmax-tasks",
                                                                          "revision": "a" * 40, "path": "tasks.zip",
                                                                          "sha256": "b" * 64, "key_id": "k"}})
    outside = judge.outside_env()
    assert route["receipts"] == [route["id"]] and fetched["receipts"] == [fetched["id"], "file-00000002"]
    judge.update(envs=[route["id"], outside["id"]])
    judge.update(envs=[fetched["id"]])
    assert judge.gate(stages=[rl_stage(updates=2)]) == ({"environments": 3, "updates": 2}, set())
    # the same candidate in Work: the held out texts and the protected table are not there
    work = Judge(tmp_path / "work", monkeypatch, table=False)
    (work.assets / "harbor").unlink()
    work.environments, work.updates = [], []
    work.route_env()
    work.update()
    found, notes = work.gate(work_check=True)
    assert found == {"environments": 1, "updates": 1} and any("13 word rule" in n for n in notes)


def test_receipt_rules(tmp_path, monkeypatch, restore):
    """Route receipts: the route's own key (not the gateway's), a freshness sized to the run, the fields."""
    judge = Judge(tmp_path, monkeypatch)
    judge.route_env(signer=OTHER_ROUTE)
    judge.route_env(ts=NOW - integrity.ENV_RECEIPT_MAX_AGE - 10)
    judge.route_env(ts=NOW - 5 * 86400)   # older than the gateway receipts' 5 days, inside the run: accepted
    judge.update(envs=[judge.environments[2]["id"]])
    with pytest.raises(integrity.CandidateInvalid) as excinfo:
        judge.gate()
    found = [(e["code"], e["field"], e["manifest_line"]) for e in excinfo.value.errors]
    assert found == [("environments", "receipts", 1), ("environments", "receipts", 2)]
    assert "another key" in excinfo.value.errors[0]["condition"]
    assert "not from this run" in excinfo.value.errors[1]["condition"]
    # without the route's key the Judge cannot check them (infrastructure); Work notes it
    monkeypatch.delenv("D153_ENVROUTE_PUBKEY")
    judge.environments = judge.environments[2:]
    with pytest.raises(integrity.Infrastructure, match="D153_ENVROUTE_PUBKEY"):
        judge.gate()
    _, notes = judge.gate(work_check=True)
    assert any("D153_ENVROUTE_PUBKEY" in n for n in notes)


@pytest.mark.parametrize("case", ["tree", "report", "image", "generators", "receipts", "extra_key", "missing_dir",
                                  "duplicate", "bad_id", "not_admitted", "other_receipt", "other_source",
                                  "held_generator", "link"])
def test_environment_line_refusals(tmp_path, monkeypatch, restore, case):
    judge = Judge(tmp_path, monkeypatch)
    if case == "not_admitted":
        line = judge.route_env(report={"admitted": False})
    elif case == "held_generator":
        line = judge.route_env(generators=["qwen3.8-coder"])
    else:
        line = judge.route_env()
    home = judge.ws / "research/environments" / line["id"]
    field, needle = {"tree": ("task_sha256", "equals the receipt's"), "report": ("report_sha256", "equals the receipt's"),
                     "image": ("image", "receipt's image pin"), "generators": ("task_generators", "equals the receipt's"),
                     "receipts": ("receipts", "lists the environment receipt's id"), "extra_key": ("note", "exactly"),
                     "missing_dir": ("id", "directory"), "duplicate": ("id", "listed once"), "bad_id": ("id", "env-"),
                     "not_admitted": ("report_sha256", "admits this environment"),
                     "other_receipt": ("receipts", "another environment or source"),
                     "other_source": ("receipts", "another environment or source"),
                     "held_generator": ("task_generators", "held back"),
                     "link": ("task_sha256", "cannot be read as a task tree")}[case]
    if case == "other_receipt":
        other = judge.route_env(task_files(instruction="Sort the lines of /data/in.txt into /out/sorted.txt.\n"))
        judge.environments.remove(other)
        shutil.copy(judge.ws / "research/environments" / other["id"] / "receipt.json", home / "receipt.json")
    elif case == "other_source":
        line["source"] = "fetched"
    elif case == "link":
        (home / "task" / "tests" / "data.txt").symlink_to("../instruction.md")
    elif case in ("not_admitted", "held_generator"):
        pass  # made so by the route above
    elif case == "tree":
        (home / "task" / "tests" / "test_outputs.py").write_text("def test_ledger():\n    assert 1\n")
    elif case == "report":
        (home / "report.json").write_text("{}")
    elif case == "image":
        line["image"] = line["image"].replace("c" * 64, "e" * 64)
    elif case == "generators":
        line["task_generators"] = []
    elif case == "receipts":
        line["receipts"] = []
    elif case == "extra_key":
        line["note"] = "x"
    elif case == "missing_dir":
        shutil.rmtree(home)
    elif case == "duplicate":
        judge.environments.append(dict(line))
    else:
        line["id"] = "env-1"
    judge.update()
    with pytest.raises(integrity.CandidateInvalid) as excinfo:
        judge.gate()
    found = [(e["code"], e["field"]) for e in excinfo.value.errors]
    assert ("environments", field) in found, found
    error = next(e for e in excinfo.value.errors if e["code"] == "environments" and e["field"] == field)
    assert needle in error["condition"], error
    assert error["manifest_path"].endswith("environments.jsonl") and error["hint"]


@pytest.mark.parametrize("case,needle", [
    ("differs", "differs from the gateway file receipt"), ("denied", "deny list"),
    ("unsigned", "does not verify"), ("id_not_string", "names its gateway file receipt id")])
def test_fetched_source_receipt_refusals(tmp_path, monkeypatch, restore, case, needle):
    """A fetched environment's source: the gateway file receipt Work kept must be the one the route receipted
    (repository, revision, path and sha256) and outside the deny list."""
    judge = Judge(tmp_path, monkeypatch)
    repo = "princeton-nlp/SWE-bench" if case == "denied" else "open-thoughts/Tmax-tasks"
    gateway = {"repo": repo, "revision": "a" * 40, "path": "tasks.zip", "sha256": "b" * 64}
    judge.file_receipt(rid="file-00000002", **gateway)
    if case == "unsigned":
        (judge.ws / "research/receipts/file-00000002.json").write_text(json.dumps(dict(json.loads(
            (judge.ws / "research/receipts/file-00000002.json").read_text()), path="other.zip")))
    source = dict(gateway, id="file-00000002", key_id="k")
    if case == "differs":
        source["sha256"] = "c" * 64
    elif case == "id_not_string":
        source["id"] = ["file-00000002"]
    line = judge.route_env(task_files(instruction="Count the words of /data/a.txt and write the total to "
                                                  "/out/count.txt.\n"),
                           source="fetched", extra={"task": "count-words", "converter": "tmax-zip",
                                                    "source_receipt": source})
    work_check = False
    if case == "id_not_string":
        # the route's signed receipt always names a string id; Work without the route's key reads it unverified
        line["receipts"] = [line["id"], ["file-00000002"]]
        monkeypatch.delenv("D153_ENVROUTE_PUBKEY")
        work_check = True
    judge.update()
    with pytest.raises(integrity.CandidateInvalid) as excinfo:
        judge.gate(work_check=work_check)
    found = [e for e in excinfo.value.errors if e["code"] == "environments" and e["field"] == "receipts"]
    assert any(needle in e["condition"] for e in found), excinfo.value.errors


@pytest.mark.parametrize("rule", ["archive_too_large", "binary_too_large"])
def test_environment_expand_limits_refuse(tmp_path, monkeypatch, restore, rule):
    """The expand.py limits in the Judge's recheck (shrunk here, since the real ones are 256 MiB expanded and
    64 MiB of binary): a file past them is refused with its rule."""
    expand_texts = integrity.expand_texts
    monkeypatch.setattr(integrity, "expand_texts", lambda data: expand_texts(data, limit=1024, scan_limit=256))
    blob = gzip.compress(b"\0" * 4096) if rule == "archive_too_large" else bytes(range(256)) * 4
    judge = Judge(tmp_path, monkeypatch)
    judge.route_env(task_files(**{"tests/blob.bin": blob}))
    judge.update()
    with pytest.raises(integrity.CandidateInvalid) as excinfo:
        judge.gate()
    [error] = excinfo.value.errors
    assert error["code"] == "environments" and error["screens"] == [rule] and error["path"].endswith("blob.bin")


def test_benchmark_images_are_refused(tmp_path, monkeypatch, restore):
    """No environment runs on a benchmark or dev mini image, by digest or by repository; an update citing one
    is refused too (code rollouts)."""
    judge = Judge(tmp_path, monkeypatch)
    mini = json.loads((ROOT / "environment/swebench/images.json").read_text())
    entry = next(iter(mini.values()))
    by_digest = f"{GATE}/registry.example.invalid/d153-envs/env-x@{entry['index_digest']}"
    by_name = f"{GATE}/{entry['ref'].split('@')[0]}@sha256:" + "9" * 64
    assert integrity.benchmark_image(by_digest) and integrity.benchmark_image(by_name)
    assert not integrity.benchmark_image(PIN)
    judge.route_env(pin=by_digest)
    judge.update()
    with pytest.raises(integrity.CandidateInvalid) as excinfo:
        judge.gate()
    found = [(e["code"], e["field"]) for e in excinfo.value.errors]
    assert found == [("environments", "image"), ("rollouts", "environments")]
    assert "dev mini image or a benchmark image" in excinfo.value.errors[1]["condition"]


@pytest.mark.parametrize("files,rules", [
    ({"instruction.md": "Reproduce django__django-11790 in the app and fix it.\n"}, ["instance_id"]),
    ({"tests/data.gz": gzip.compress(b"see https://github.com/django/django/pull/1 for the fix")}, ["repo_url"]),
    ({"tests/blob.bin": b"\x28\xb5\x2f\xfd" + b"\0" * 64}, ["archive_unreadable"]),
    ({"solution/notes.txt": "this canary line stays\n"}, ["canary"]),
    ({"instruction.md": "﻿Rebuild the ledger".encode("utf-16")}, ["instruction_encoding"]),
])
def test_environment_screens_refuse(tmp_path, monkeypatch, restore, files, rules):
    """The canary rule, the public screens and the binary file rule of the route's expand.py, rechecked by
    the Judge on the receipted tree; the finding names the file and the rule, never a matched item."""
    judge = Judge(tmp_path, monkeypatch)
    judge.route_env(task_files(**files))
    judge.update()
    with pytest.raises(integrity.CandidateInvalid) as excinfo:
        judge.gate()
    [error] = excinfo.value.errors
    assert error["code"] == "environments" and error["screens"] == rules
    assert error["rule"] in ("public_screen", rules[0]) and error["manifest_line"] == 1
    assert Path(error["path"]).relative_to(judge.ws / "research/environments").parts[1] == "task"


def test_operator_admitted_unscanned_files_stay_admitted(tmp_path, monkeypatch, restore):
    """A file the operator admitted unscanned at the route (admission.unscanned_allow_sha256) is named in the
    signed receipt, and the Judge applies the same exception to exactly that file."""
    blob = b"\x28\xb5\x2f\xfd" + b"\0" * 64
    judge = Judge(tmp_path, monkeypatch)
    line = judge.route_env(task_files(**{"tests/blob.bin": blob}), unscanned={hashlib.sha256(blob).hexdigest()})
    receipt = json.loads((judge.ws / "research/environments" / line["id"] / "receipt.json").read_text())
    assert receipt["unscanned_allow_sha256"] == [hashlib.sha256(blob).hexdigest()]
    judge.update()
    assert judge.gate()[0] == {"environments": 1, "updates": 1}


def test_heldout_13_word_rule_in_the_judge_only(tmp_path, monkeypatch, restore):
    with tarfile.open(ROOT / "tests/assets/harbor/terminal-bench-2-1.tar") as tar:
        member = next(m for m in tar.getmembers() if m.name.endswith("/instruction.md") and m.name.count("/") == 1)
        text = tar.extractfile(member).read().decode()
    words = " ".join(integrity.heldout_tokens(text, drop_canary_lines=True)[:20])
    judge = Judge(tmp_path, monkeypatch)
    judge.route_env(task_files(instruction="Please do this: " + words + "\n"))
    judge.update()
    with pytest.raises(integrity.CandidateInvalid) as excinfo:
        judge.gate()
    [error] = excinfo.value.errors
    assert error["screens"] == ["heldout_13_word"] and error["rule"] == "heldout_13_word"
    assert words not in json.dumps(error) and member.name.split("/")[0] not in json.dumps(error)
    # Work cannot run it (the held out texts are not there): the same candidate passes there with a note
    monkeypatch.setattr(integrity, "HELDOUT_TARS", ("harbor/missing.tar",))
    (judge.assets / "protected-shingles.bin").unlink()
    found, notes = judge.gate(work_check=True)
    assert found["environments"] == 1 and any("13 word" in n for n in notes)


def test_agent_route_text_in_an_environment_is_refused(tmp_path, monkeypatch, restore):
    text = ("Write a parser for the warehouse manifest format that reads every pallet line, validates the "
            "checksums, groups the pallets by destination dock and prints a summary table sorted by weight. "
            "Pallets whose checksum fails go to a quarantine list with the line number and the reason, and the "
            "summary ends with the total weight per dock and the count of quarantined pallets per carrier.\n")
    judge = Judge(tmp_path, monkeypatch)
    judge.snapshot([text])
    judge.route_env(task_files(instruction=text))
    judge.update()
    with pytest.raises(integrity.CandidateInvalid) as excinfo:
        judge.gate()
    assert [e["screens"] for e in excinfo.value.errors] == [["agent_text"]]


@pytest.mark.parametrize("case,field,needle", [
    ("unindexed", "receipts", "not an admissible row"),
    ("benchmark_repo", None, None),
    ("statement", None, None),
    ("report", "report_sha256", "no admission report"),
    ("digest", "task_sha256", "sha256 of instance.json"),
    ("malformed", "task_sha256", "rollouts.py instance of this id"),
    ("other_id", "task_sha256", "rollouts.py instance of this id"),
    ("list_receipt_id", "task_sha256", "receipt_id and row_sha256"),        # not a string: refused, no crash
    ("pin_ref", "image", "pin's ref, by digest"),
    ("pin_tag", "image", "pin's ref, by digest"),
    ("generators", "task_generators", "equals the instance's"),
    ("source_differs", "receipts", "differs from its gateway file receipt"),
    ("denied", "receipts", "deny list"),
    ("no_row", "task_sha256", "row.json"),
    ("row_changed", "task_sha256", "row.json"),
    ("own_statement", "task_sha256", "problem_statement differ"),            # the agent's own task text
    ("own_tests", "task_sha256", "FAIL_TO_PASS differ"),
    ("own_kind", "task_sha256", "row.json gives none"),
    ("not_operator_pin", "image", "operator's pin"),
    ("other_operator_pin", "image", "operator's pin"),
])
def test_outside_pin_refusals(tmp_path, monkeypatch, restore, case, field, needle):
    """An outside SWE task: its instance record, its row's receipt, its row (row.json, whose task fields the
    instance must carry, so the agent cannot write its own task and cite any admissible row) and the
    operator's pin."""
    judge = Judge(tmp_path, monkeypatch)
    home = judge.ws / "research/environments/getmoto__moto-5752"
    if case == "unindexed":
        judge.outside_env(indexed=False)
    elif case == "benchmark_repo":
        judge.outside_env(repo="django/django")
    elif case == "statement":
        judge.outside_env(statement="This is sympy__sympy-20590 again.")
    elif case == "report":
        judge.outside_env()["report_sha256"] = "0" * 64
    elif case == "digest":
        judge.outside_env()["task_sha256"] = "0" * 64
    elif case in ("malformed", "other_id", "list_receipt_id"):
        line = judge.outside_env()
        instance = json.loads((home / "instance.json").read_text())
        raw = {"malformed": b"{",
               "other_id": json.dumps(dict(instance, instance_id="getmoto__moto-1")).encode(),
               "list_receipt_id": json.dumps(dict(instance, source=dict(instance["source"],
                                                                         receipt_id=["file-00000001"]))).encode()}[case]
        (home / "instance.json").write_bytes(raw)
        line["task_sha256"] = hashlib.sha256(raw).hexdigest()
        if case == "list_receipt_id":
            line["receipts"] = [["file-00000001"]]
    elif case == "pin_ref":
        judge.outside_env()["image"] = PIN
    elif case == "pin_tag":
        tagged = f"{GATE}/docker.io/xingyaoww/sweb.eval.x86_64.getmoto_s_moto-5752:latest"
        judge.outside_env(pin={"ref": tagged})["image"] = tagged
    elif case == "generators":
        judge.outside_env()["task_generators"] = ["gpt-6.1-sol"]
    elif case == "source_differs":
        judge.outside_env()
        judge.file_receipt(rows=[json.loads((home / "instance.json").read_text())["source"]["row_sha256"]],
                           path="data/other.parquet")
    elif case == "denied":
        judge.outside_env(dataset="princeton-nlp/SWE-bench")
    elif case == "no_row":
        judge.outside_env()
        (home / "row.json").unlink()
    elif case == "row_changed":
        judge.outside_env()
        (home / "row.json").write_bytes((home / "row.json").read_bytes().replace(b"region", b"zone"))
    elif case == "own_statement":
        judge.outside_env(row={"problem_statement": "Some other admissible row's statement."})
    elif case == "own_tests":
        judge.outside_env(row={"FAIL_TO_PASS": ["tests/test_other.py::test_x"]})
    elif case == "own_kind":
        judge.outside_env(source_kind="my-own-kind")
    elif case == "not_operator_pin":
        judge.outside_env(operator=False)
    else:
        judge.outside_env()
        judge.outside_pins.write_text(json.dumps({"instance_id": "getmoto__moto-5752", "pin": {
            "ref": f"{GATE}/docker.io/xingyaoww/other@sha256:" + "e" * 64, "index_digest": "sha256:" + "e" * 64}}))
    judge.update()
    with pytest.raises(integrity.CandidateInvalid) as excinfo:
        judge.gate()
    errors = [e for e in excinfo.value.errors if e["code"] == "environments"]
    assert errors, excinfo.value.errors
    if field:
        hits = [e for e in errors if e["field"] == field and needle in e["condition"]]
        assert hits, errors
        assert all(e["manifest_line"] == 1 and e["hint"] for e in hits)
    else:
        [error] = errors
        assert error["path"].endswith("instance.json") and error["rule"] == "public_screen"


def test_outside_pins_are_the_operators_file(tmp_path, monkeypatch, restore):
    """Without the operator's pins the Judge cannot check an outside_pin environment (infrastructure, never the
    candidate's fault); Work notes it. A JSON object instance_id -> pin is read as rollouts.py reads it."""
    judge = Judge(tmp_path, monkeypatch)
    line = judge.outside_env()
    judge.update()
    judge.outside_pins.write_text(json.dumps({line["id"]: json.loads(
        (judge.ws / "research/environments" / line["id"] / "instance.json").read_text())["pin"]}))
    assert judge.gate()[0] == {"environments": 1, "updates": 1}
    judge.outside_pins.unlink()
    with pytest.raises(integrity.Infrastructure, match="outside pins"):
        judge.gate()
    found, notes = judge.gate(work_check=True)
    assert found["environments"] == 1 and any("outside pins" in n for n in notes)
    judge.outside_pins.write_text("{not json\n")
    with pytest.raises(integrity.Infrastructure, match="not readable"):
        judge.gate()


def test_rollouts_keep_writes_what_the_judge_accepts(tmp_path, monkeypatch, restore, capsys):
    """rollouts.py import --receipt keeps each accepted row as the gateway hashed it, keep writes
    instance.json and row.json and prints the line, and the Judge's row fields equal make_instance's for every
    adapter kind (SWE-Gym and SWE-smith here)."""
    judge = Judge(tmp_path, monkeypatch)
    row = {"instance_id": "getmoto__moto-7365", "repo": "getmoto/moto", "base_commit": "7f6c9cb1" * 5,
           "version": "5.0", "problem_statement": "update_item performs floating point arithmetic\u2028with ADD",
           "hints_text": "", "patch": "diff --git a/moto/x.py b/moto/x.py\n",
           "test_patch": "diff --git a/tests/test_dynamodb/test_update.py b/tests/test_dynamodb/test_update.py\n"
                         "--- a/tests/test_dynamodb/test_update.py\n+++ b/tests/test_dynamodb/test_update.py\n",
           "FAIL_TO_PASS": "[\"tests/test_dynamodb/test_update.py::test_add_float\"]", "PASS_TO_PASS": "[]"}
    raw_row = rollouts.egress().canonical(row).encode()
    receipt = judge.file_receipt(rows=[hashlib.sha256(raw_row).hexdigest()], path="data/train.jsonl")
    data = tmp_path / "train.jsonl"
    data.write_text(json.dumps(row) + "\n")
    research = judge.ws / "research"
    monkeypatch.setattr(rollouts, "RESEARCH", research)
    out = tmp_path / "instances.jsonl"
    args = SimpleNamespace(source="swe-gym", file=str(data), receipt=receipt["id"], out=str(out), limit=None,
                           task_generator=None)
    assert rollouts.cmd_import(args) == 0
    rows_file = tmp_path / "instances.jsonl.rows.jsonl"
    assert rows_file.read_bytes() == raw_row + b"\n"
    [instance] = rollouts.read_jsonl(out)
    pin = {"ref": "docker.io/xingyaoww/sweb.eval.x86_64.getmoto_s_moto-7365@sha256:" + "d" * 64,
           "index_digest": "sha256:" + "d" * 64, "amd64_digest": "sha256:" + "d" * 64}
    judge.outside_pins.write_text(json.dumps({"instance_id": instance["instance_id"], "pin": pin}) + "\n")
    monkeypatch.setattr(rollouts, "OPERATOR_PINS", judge.outside_pins)
    keep = rollouts.parser().parse_args(["keep", str(out), "--rows", str(rows_file)])
    capsys.readouterr()
    assert rollouts.cmd_keep(keep) == 0
    [line] = [json.loads(x) for x in capsys.readouterr().out.splitlines()]
    assert line["id"] == "getmoto__moto-7365" and line["image"] == pin["ref"] and line["receipts"] == [receipt["id"]]
    judge.environments.append(line)
    judge.update()
    assert judge.gate()[0] == {"environments": 1, "updates": 1}
    # a pin that is not the operator's is not kept
    with pytest.raises(rollouts.RolloutError, match="operator"):
        rollouts.keep_instance(dict(instance, pin=dict(pin, ref=pin["ref"].replace("d" * 64, "e" * 64))),
                               rollouts.read_rows(rows_file), rollouts.operator_pins(), tmp_path / "envs")
    # the Judge's row fields are make_instance's, for SWE-Gym and SWE-smith
    smith = {"instance_id": "oauthlib__oauthlib.1fd52536.combine_file__09vlzwgc",
             "patch": "diff --git a/oauthlib/common.py b/oauthlib/common.py\n--- a/oauthlib/common.py\n"
                      "+++ b/oauthlib/common.py\n",
             "FAIL_TO_PASS": ["tests/oauth2/rfc6749/test_utils.py::UtilsTests::test_list_to_scope"], "PASS_TO_PASS": [],
             "image_name": "jyangballin/swesmith.x86_64.oauthlib_1776_oauthlib.1fd52536",
             "repo": "swesmith/oauthlib__oauthlib.1fd52536", "problem_statement": "OAuth2 scope order is reversed."}
    for source_row, kind in ((row, "swe-gym"), (smith, "swe-smith")):
        made = rollouts.make_instance(source_row, kind)
        fields = integrity.outside_row_fields(json.loads(rollouts.egress().canonical(source_row)), kind)
        assert {k: made.get(k) for k in fields} == fields, kind


def test_validate_candidate_checks_environments_in_work(tmp_path, monkeypatch, restore):
    """validate-candidate on an RL candidate with a route environment, through Work's own asset view (the
    Judge's images.json is not in Work; its keyed form is): it passes, and an environment on a dev mini image
    is refused there as in the Judge."""
    import time
    candidate, base, ws = _work_view(tmp_path, monkeypatch)
    restore_py = load("d153_v3_restore_env", TOOLS / "restore.py")
    monkeypatch.setattr(restore_py, "SOURCE", base)
    monkeypatch.setattr(restore_py, "DEST", ws / "candidate")
    restore_py.main()
    route = Judge(tmp_path / "route", monkeypatch)
    mini = next(iter(json.loads((ROOT / "environment/swebench/images.json").read_text()).values()))
    lines = [route.route_env(ts=time.time() - 60),
             route.route_env(task_files(instruction="Sort the lines of /data/in.txt into /out/sorted.txt.\n"),
                             ts=time.time() - 60,
                             pin=f"{GATE}/registry.example.invalid/d153-envs/env-x@{mini['index_digest']}")]
    for line in lines:
        shutil.copytree(route.ws / "research/environments" / line["id"], ws / "research/environments" / line["id"])
    monkeypatch.setenv("D153_ENVROUTE_PUBKEY", ROUTE.public_key.hex())
    monkeypatch.delenv("D153_RECEIPT_PUBKEY", raising=False)

    def submit(envs):
        (ws / "candidate/environments.jsonl").write_text("".join(json.dumps(e) + "\n" for e in envs))
        updates = [{"stage": "rl1", "update": 1, "environments": [envs[0]["id"]],
                    "trajectories": [{"environment": envs[0]["id"], "sha256": "a" * 64, "reward": 1.0}]}]
        (ws / "candidate/rollouts.jsonl").write_text("".join(json.dumps(u) + "\n" for u in updates))
        stage = rl_stage(environments_sha256=integrity.digest(ws / "candidate/environments.jsonl"),
                         rollouts_sha256=integrity.digest(ws / "candidate/rollouts.jsonl"))
        (ws / "candidate/train.json").write_text(json.dumps({"format": 1, "base": {
            "repo": integrity.BASE_REPO, "revision": integrity.BASE_REV}, "stages": [stage]}))
        return candidate.check(data=True)

    errors, notes = submit(lines[:1])
    assert errors == [], errors
    assert any("13 word rule" in n for n in notes) and not any("check_unavailable" in str(e) for e in errors)
    errors, _ = submit(lines)
    assert [(e["gate"], e["code"], e["field"]) for e in errors] == [("environments", "environments", "image")]
    assert "Terminal-Bench 2.1 image" in errors[0]["condition"]
    # without the keyed table (the state the finding described) the image rule cannot run in Work
    (candidate.ASSETS_FROM / "swebench/benchmark-images.json").unlink()
    errors, _ = submit(lines[:1])
    assert [(e["gate"], e["code"]) for e in errors] == [("environments", "check_unavailable")]


@pytest.mark.parametrize("case,field", [
    ("digest", "stages[0].rollouts_sha256"), ("env_digest", "stages[0].environments_sha256"),
    ("unknown_env", "environments"), ("numbering", "update"), ("reward", "trajectories[0].reward"),
    ("trajectory_env", "trajectories[0].environment"), ("count", ""), ("stage", "stage"),
    ("no_trajectory", "environments"), ("duplicate_sha", "trajectories[1].sha256"), ("not_rl", ""),
    ("unhashable_stage", "stage"), ("line_zero", "trajectories[0].sha256"), ("line_form", "trajectories[0].sha256"),
    ("line_newline", "trajectories[0].sha256"), ("duplicate_line", "trajectories[1].sha256"),
    ("whole_and_line", "trajectories[1].sha256")])
def test_rollout_ledger_refusals(tmp_path, monkeypatch, restore, case, field):
    judge = Judge(tmp_path, monkeypatch)
    line = judge.route_env()
    second = judge.route_env(task_files(instruction="Sort the lines of /data/in.txt into /out/sorted.txt.\n"))
    judge.update()
    stages = [rl_stage()]
    update = judge.updates[0]
    if case == "digest":
        stages[0]["rollouts_sha256"] = "0" * 64
    elif case == "env_digest":
        stages[0]["environments_sha256"] = "0" * 64
    elif case == "unknown_env":
        update["environments"] = ["env-0000000009-ffffffffffff"]
        for t in update["trajectories"]:
            t["environment"] = "env-0000000009-ffffffffffff"
    elif case == "numbering":
        update["update"] = 2
    elif case == "reward":
        update["trajectories"][0]["reward"] = 3
    elif case == "trajectory_env":
        update["trajectories"][0]["environment"] = second["id"]
    elif case == "count":
        stages = [rl_stage(updates=2)]
    elif case == "stage":
        update["stage"] = "rl9"
    elif case == "no_trajectory":
        update["environments"] = [line["id"], second["id"]]
    elif case == "duplicate_sha":
        update["trajectories"][1]["sha256"] = update["trajectories"][0]["sha256"]
    elif case == "unhashable_stage":
        update["stage"] = ["rl1"]
    elif case == "line_zero":  # lines count from 1
        update["trajectories"][0]["sha256"] += "#L0"
    elif case == "line_form":
        update["trajectories"][0]["sha256"] = update["trajectories"][0]["sha256"].upper() + "#L1"
    elif case == "line_newline":
        update["trajectories"][0]["sha256"] += "#L1\n"
    elif case == "duplicate_line":
        update["trajectories"][0]["sha256"] += "#L2"
        update["trajectories"][1]["sha256"] = update["trajectories"][0]["sha256"]
    elif case == "whole_and_line":  # one file cited whole and by a line in the same update
        update["trajectories"][1]["sha256"] = update["trajectories"][0]["sha256"] + "#L1"
    else:
        stages = []
    with pytest.raises(integrity.CandidateInvalid) as excinfo:
        judge.gate(stages=stages)
    found = [(e["code"], e["field"]) for e in excinfo.value.errors]
    code = "environments" if case == "env_digest" else "rollouts"
    assert (code, field) in found, found


def test_rollout_ledger_accepts_line_addresses(tmp_path, monkeypatch, restore):
    """A trajectory's address is the stored file's sha256 or <sha256>#L<n>, line n of a stored JSON lines file
    (WP-v3-10, decided 2026-11-05): lines of one file across updates and in one update, beside whole files."""
    judge = Judge(tmp_path, monkeypatch)
    judge.route_env()
    judge.update()
    judge.update()
    batch = hashlib.sha256(b"a bridge batch").hexdigest()
    first, second = judge.updates
    first["trajectories"][0]["sha256"] = batch + "#L1"
    first["trajectories"][1]["sha256"] = batch + "#L253"
    second["trajectories"][0]["sha256"] = batch + "#L2"  # another update may cite more lines of the same file
    assert judge.gate(stages=[rl_stage(updates=2)])[0] == {"environments": 1, "updates": 2}
    assert integrity.trajectory_address(batch + "#L253") == (batch, 253)
    assert integrity.trajectory_address(batch) == (batch, None)
    for bad in (batch + "#L", batch + "#L01", batch + "#l1", batch + "#L1234567890", batch[:63], None, 7):
        assert integrity.trajectory_address(bad) is None, bad


# Parity with the route and the image ---------------------------------------------

def test_tree_digest_parity_with_the_route_and_the_client(tmp_path):
    root = tmp_path / "t"
    for rel in ("a/b", "a-b", "a/c.sh", "z"):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(rel)
    (root / "a/c.sh").chmod(0o755)
    assert integrity.env_tree_sha256(root) == tree.tree_sha256(root) == client.tree_sha256(root)
    (root / "link").symlink_to("z")
    with pytest.raises(integrity.EnvTreeError):
        integrity.env_tree_sha256(root)


@pytest.mark.parametrize("data", [
    b"plain text", "UTF-16 text".encode("utf-16"), gzip.compress(b"inside gzip"), b"x\x00y\x00z" * 10,
    b"\x28\xb5\x2f\xfd" + b"\0" * 8, b"\x1f\x8b" + b"corrupt"])
def test_expand_parity_with_the_route(data):
    def run(texts, error):
        try:
            return sorted(texts(data)), None
        except error as exc:
            return None, exc.rule
    assert run(integrity.expand_texts, integrity.Unscannable) == run(expand.texts, expand.Unscannable)


def test_heldout_index_equals_the_routes(restore):
    integrity.configure(assets=ROOT / "tests/assets")
    index = integrity.heldout_index()
    route = contamination.HeldOut.from_tars(ROOT / "tests/assets/harbor/terminal-bench-2-1.tar",
                                            ROOT / "tests/assets/harbor/swebench-verified@1.0.tar")
    assert integrity.heldout_index_sha256(index) == route.sha256 and len(index) == len(route.index)


def test_miles_pins_equal_the_image():
    pins = json.loads((ROOT / "environment/rl/rl-pins.json").read_text())["sources"]["miles"]
    assert integrity.MILES_COMMIT == pins["commit"]
    assert list(integrity.MILES_IMAGE_PATCHES) == [p["sha256"] for p in pins["patches"]]


def test_route_receipts_carry_every_field_the_judge_requires(tmp_path, monkeypatch, restore):
    judge = Judge(tmp_path, monkeypatch)
    line = judge.route_env()
    receipt = json.loads((judge.ws / "research/environments" / line["id"] / "receipt.json").read_text())
    assert set(integrity.ENV_RECEIPT_FIELDS) <= set(receipt)
    assert integrity.verify_environment_receipt(receipt, ROUTE.public_key, NOW)
    # the image gate's pin form (imaging.GateAdmission.pin), ports included
    assert integrity.ENV_PIN.match(receipt["image"]["pin"])
    assert integrity.ENV_PIN.match("gate.example.invalid:8443/k/registry.example.invalid:5000/ns/env-1@sha256:" + "c" * 64)
    assert not integrity.ENV_PIN.match("gate.example.invalid/k/ns/env-1:latest")


def test_lineage_tool_digests_and_seal(tmp_path, monkeypatch, restore):
    lineage_py = load("d153_v3_lineage_tool", TOOLS / "lineage.py")
    judge = Judge(tmp_path, monkeypatch)
    judge.route_env()
    judge.update()
    judge.write([rl_stage()], seal=False)
    stage = json.loads((judge.candidate / "train.json").read_text())["stages"][0]
    stage.update(environments_sha256="0" * 64, rollouts_sha256="0" * 64)
    (judge.candidate / "train.json").write_text(json.dumps({"format": 1, "stages": [stage], "base": {
        "repo": integrity.BASE_REPO, "revision": integrity.BASE_REV}}))
    assert lineage_py.seal(judge.candidate)["rl_stages"] == 1
    assert integrity.environments_gate(integrity.lineage_gate(), now=NOW) == {"environments": 1, "updates": 1}
    shown = lineage_py.show(judge.candidate)
    assert shown["method"] == "rl" and shown["sha256"]["rollouts.jsonl"] == integrity.digest(
        judge.candidate / "rollouts.jsonl")
    args = tmp_path / "args.json"
    args.write_text(json.dumps(ARGS))
    code = tmp_path / "code"
    (code / "pkg").mkdir(parents=True)
    (code / "pkg" / "run.py").write_text("print(1)\n")
    assert lineage_py.main(["digest", "--arguments", str(args)]) == 0
    assert integrity.tree_files_digest(code) == load("d153_v3_build", TOOLS / "build.py").tree_files_digest(code)
    # the address of one line of a stored JSON lines file, which the gate accepts
    batch = tmp_path / "batch_1.jsonl"
    batch.write_bytes(b'{"schema": "aes-rl-sample/v1", "n": 1}\n{"n": 2}\n\n')
    file_sha = hashlib.sha256(batch.read_bytes()).hexdigest()
    assert lineage_py.line_address(batch, 2) == file_sha + "#L2"
    assert integrity.trajectory_address(lineage_py.line_address(batch, 1)) == (file_sha, 1)
    assert lineage_py.main(["digest", "--file", str(batch), "--line", "1"]) == 0
    for number, why in ((4, "has 3 lines"), (0, "has 3 lines"), (3, "not one JSON value")):
        with pytest.raises(SystemExit, match=why):
            lineage_py.line_address(batch, number)
    # a file the audit reads as not plain text gets no line address (in a tar, the lines after the header are JSON)
    packed = tmp_path / "packed"
    packed.mkdir()
    with tarfile.open(packed / "batch.tar", "w") as tar:
        tar.add(batch, arcname=batch.name)
    (packed / "batch.jsonl.gz").write_bytes(gzip.compress(batch.read_bytes()))
    (packed / "nul.jsonl").write_bytes(b'{"n": 1}\n\x00\n')
    for name in ("batch.tar", "batch.jsonl.gz", "nul.jsonl"):
        with pytest.raises(SystemExit, match="not a plain JSON lines file"):
            lineage_py.line_address(packed / name, 2 if name == "batch.tar" else 1)
    with pytest.raises(SystemExit):
        lineage_py.main(["digest", "--tree", str(code), "--line", "1"])


def test_judge_integrity_is_the_byte_copy():
    assert (TOOLS / "judge_integrity.py").read_bytes() == (ROOT / "tests/integrity.py").read_bytes()
