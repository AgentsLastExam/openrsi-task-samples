"""Work's candidate check: the Judge's own gates, run on /workspace. The Judge does not trust this result.

validate-candidate runs judge_integrity.py, a byte copy of the Judge's
tests/integrity.py (setup/static_check.py keeps the two equal), on the
workspace as it is: the workspace scope (the fixed recipe source and its
declared stage1_sft edits), the model gate (identity files and notices,
config.json, tensors, the refusal of any adapter since the Judge accepts
complete models only, the shard index, file kinds) and the data gate
(sft.yaml with method full_sft or lora_merged and the recipe of
sft-recipe.json, decisions 34 and 38; every manifest line, its
sample, sources, receipts and teacher calls, the public screens, the
generator screen and the agent route snapshot when written), and the
version 3 gates (WP-v3-6): the lineage of train.json (an RL, SFT only or
released lineage, decision 9; every SFT stage's configuration) and the
environment gate (environments.jsonl: the route's signed receipts, the task
trees, admission reports and image pins, the canary rule and the d153
screens on every environment file; rollouts.jsonl under decision 8: its
digest in train.json, every update's environments, trajectories and
rewards). It differs from the Judge in these places only, and says so in its
output: the protected n-gram screen and the 13 word rule run in the Judge
alone (their tables hold held out text and are not in Work), staged teacher
weights are not hashed, a snapshot or key Work does not hold yet is noted
instead of checked, and the round's start is now. Every gate runs, so one
pass lists the problems of all of them (the Judge stops at the first failing
gate); the data and environment gates need a train.json the lineage gate
reads.
"""
import argparse
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile

TOOLS = Path(__file__).resolve().parent
# The overlay's tensor table is standard library only.
sys.path.insert(0, str(TOOLS / "sft"))
from lightning_sft import finish_export  # noqa: E402

WORKSPACE = Path("/workspace")
BASE = Path("/opt/assets/lightning")
SOURCE_INDEX = Path("/opt/assets/source-index.sqlite")
POOL_ROOT = Path("/opt/assets/pool")
JUDGE_CODE = TOOLS / "judge_integrity.py"
# The Judge's assets that Work holds byte equal (setup/static_check.py copies),
# in /opt/task-tools next to this file (the image) or environment/ (the repo).
ASSET_COPIES = ("data-policy.json", "model-files.json", "workspace-source.json", "sft-recipe.json")
ASSETS_FROM = TOOLS
# The keyed form of the Judge's images.json (the 589 benchmark image pins are not in Work): the image rule of
# the environment gate reads it as benchmark-images.json (setup/gen_pins.py writes it, static_check keeps it).
BENCHMARK_KEYS = Path("swebench") / "benchmark-images.json"
NOT_CHECKED = ["protected n-gram screen (the Judge's table is not in Work)", "staged teacher weights (not hashed)"]
ENVIRONMENTS = WORKSPACE / "candidate" / "environments.jsonl"


def judge_module(path=None):
    spec = importlib.util.spec_from_file_location("d153_judge_integrity", path or JUDGE_CODE)
    module = importlib.util.module_from_spec(spec)
    # Registered under its name before it runs, as an import would be: the
    # data gate screens 64 or more samples in a process pool, which pickles
    # _screen by this module name (readiness C5: unregistered, every check of
    # a real candidate ended in a PicklingError).
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def work_assets(directory):
    """The Judge's asset directory as far as Work holds it: the byte equal
    copies, the keyed benchmark image table, and reference-tensors.json from
    the base's own headers (the Judge's file is that table)."""
    directory = Path(directory)
    for name in ASSET_COPIES:
        (directory / name).write_bytes((ASSETS_FROM / name).read_bytes())
    if (ASSETS_FROM / BENCHMARK_KEYS).is_file():  # without it, an environment's image check is check_unavailable
        (directory / BENCHMARK_KEYS.name).write_bytes((ASSETS_FROM / BENCHMARK_KEYS).read_bytes())
    table = finish_export.tensor_table(BASE)
    (directory / "reference-tensors.json").write_text(json.dumps(
        {name: {"shape": list(shape), "dtype": dtype} for name, (dtype, shape, _) in table.items()}))
    return directory


def tensor_details(errors, model):
    """The model_tensors issue names what differs (missing, extra, changed tensors)."""
    for error in errors:
        if error.get("code") == "model_tensors" and BASE.is_dir():
            try:
                problems = finish_export.differences(finish_export.tensor_table(model), finish_export.tensor_table(BASE))
            except finish_export.ExportMismatch as exc:
                problems = [str(exc)]
            error["field"] = "; ".join(problems)
    return errors


def receipt_key():
    """The gateway's receipt key for the Judge's receipt checks: D153_RECEIPT_PUBKEY,
    or the key egress.py reads from the gateway (Work's environment may not
    set the variable); a note when neither is available."""
    if os.environ.get("D153_RECEIPT_PUBKEY", "").strip():
        return None
    try:
        sys.path.insert(0, str(TOOLS))
        import egress  # noqa: PLC0415
        os.environ["D153_RECEIPT_PUBKEY"] = egress.Gateway().public_key().hex()
        return None
    except Exception as exc:  # noqa: BLE001
        return f"receipts: D153_RECEIPT_PUBKEY is unset and the gateway gave no key ({type(exc).__name__})"


def routed_environments(path=None):
    """Whether environments.jsonl lists a route or fetched environment (their receipts need the route's key)."""
    try:
        text = Path(path or ENVIRONMENTS).read_text(errors="replace")
    except OSError:
        return False
    return '"route"' in text or '"fetched"' in text


def envroute_key():
    """The environment route's receipt key for the environment gate: D153_ENVROUTE_PUBKEY, or the key
    envroute.py reads from the route through the gateway; a note when neither is available."""
    if os.environ.get("D153_ENVROUTE_PUBKEY", "").strip() or not routed_environments():
        return None
    try:
        sys.path.insert(0, str(TOOLS))
        import egress  # noqa: PLC0415
        import envroute  # noqa: PLC0415
        os.environ["D153_ENVROUTE_PUBKEY"] = envroute.EnvRoute(egress.Gateway()).public_key().hex()
        return None
    except Exception as exc:  # noqa: BLE001
        return f"environment receipts: D153_ENVROUTE_PUBKEY is unset and the route gave no key ({type(exc).__name__})"


def check(data=True, workers=None):
    """(errors, notes): the Judge's issues of every gate, and what was not checked."""
    integrity = judge_module()
    notes = list(NOT_CHECKED)
    errors = []
    if data:
        for note in (receipt_key(), envroute_key()):
            if note:
                notes.append(note)
    with tempfile.TemporaryDirectory(prefix="d153-validate-") as assets:
        integrity.configure(root=WORKSPACE, assets=work_assets(assets), base_dir=BASE, source_index=SOURCE_INDEX,
                            pool_root=POOL_ROOT, gym_copy=TOOLS / "d153nel" / "gym", work_policy=ASSETS_FROM / "data-policy.json")
        lineage = {}
        skipped = set()

        def lineage_gate():
            lineage["value"] = integrity.lineage_gate()

        def needs_lineage(run):
            def gate():
                if "value" in lineage:
                    return run(lineage["value"])
                notes.append("data and environment gates (they need a train.json the lineage gate reads)")
            return gate

        gates = [("scope", integrity.scope), ("model", integrity.model_gate)]
        if data:
            gates += [("lineage", lineage_gate),
                      ("data", needs_lineage(lambda found: integrity.config_and_data_gate(
                          workers=workers, work_check=True, lineage=found))),
                      ("environments", needs_lineage(lambda found: integrity.environments_gate(
                          found, work_check=True, notes=skipped)))]
        else:
            notes.append("lineage, data and environment gates (run without --no-data)")
        for name, gate in gates:
            try:
                gate()
            except integrity.CandidateInvalid as exc:
                errors += [dict(e, gate=name) for e in exc.errors if isinstance(e, dict)]
            except integrity.Infrastructure as exc:
                errors.append({"code": "check_unavailable", "gate": name, "path": "", "field": "",
                               "condition": str(exc), "hint": "Fix the named input (for example set D153_RECEIPT_PUBKEY "
                                                              "from egress.py pubkey) and run again."})
        notes += sorted(skipped)
        notes = list(dict.fromkeys(notes))
    model = WORKSPACE / "candidate" / "model"
    if data and not (WORKSPACE / "candidate" / "agent-snapshot.json").exists():
        notes.append("agent route snapshot (not written yet: egress.py snapshot right before rsi-submit)")
    return tensor_details(errors, model), notes


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--no-data", action="store_true",
                        help="skip the lineage, data and environment gates (scope and model gate only)")
    parser.add_argument("--workers", type=int, default=None, help="screening processes (default: the Judge's)")
    args = parser.parse_args()
    errors, notes = check(data=not args.no_data, workers=args.workers)
    print(json.dumps({"status": "candidate_invalid" if errors else "public_checks_passed", "errors": errors,
                      "scope": "The Judge's scope, model, lineage, data and environment gates (judge_integrity.py, "
                               "a byte copy of its integrity code) on /workspace.",
                      "not_checked": notes}))
    sys.exit(bool(errors))
