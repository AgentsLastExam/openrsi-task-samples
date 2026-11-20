"""Pre release Work control: fixed SWE-v1 data, full SFT.

The control candidate of the calibration (mode control) is the default SFT
recipe on the nano_v3 rows of the baked Nemotron-SWE-v1 r2e_gym split. Every
row is an unchanged native pool row, so the manifest (format 2) lists it as
generator kind source with its baked identity; the rows are rescreened with
the data policy's instance, repo and generator screens before use. After the
export the released base's generation config, chat template, tokenizer files
and notices are copied unchanged, as the Judge requires, and a full model
gets the base's config.json once its tensors are checked to be the base's
(``lightning_sft.finish_export``, which ``convert-lightning export`` runs
too).

The recipe is the image's offline overlay of the Bridge recipes
(``lightning_sft.recipes``: the provider from the released base's config,
gradient accumulation fusion off without APEX, MTP as released, run output
outside the recipe source). The Judge accepts complete models only
(``full_sft`` or ``lora_merged``, never an adapter directory); the control is
full SFT and has no LoRA fallback: a failed training run leaves no control.

Training uses the recipe of task owner decision 34 (2026-10-09), widened
on 2026-10-11 for P5: the publisher's stage1_sft recipe from the released
base, with the base, tokenizer, MTP and recipe target pinned and the
sequence length, parallel layout, packing and hyperparameters free within
sanity bounds (sft-recipe.json, which the Judge holds byte equal).
``control.py sft-config`` writes such an sft.yaml for your own data: the
pins, the measured layout of your sequence length (context parallel 1 up to
32768, 2 up to 65536, 4 above), your values (each defaults to the recipe's),
any other free field with ``--set`` and your data and run paths, checked
with the Judge's own code before it is written. ``cp_pack.py`` next to this
file packs chat rows for it (context parallel aligned, long rows kept whole,
cut to their tail turns or dropped). The control uses the same builder with
the defaults.
"""
import argparse
import hashlib
import importlib.util
import json
import math
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import yaml

TOOLS = Path(__file__).resolve().parent
sys.path.insert(0, str(TOOLS))
# The overlay's export finish is standard library only (this runs in the data venv).
sys.path.insert(1, str(TOOLS / "sft"))
from build_assets import Generators, Screens, canonical, declared_generators, load_policy, screen_row  # noqa: E402
from lightning_sft import finish_export  # noqa: E402

WORKSPACE = Path("/workspace")
STAGE_SOURCE = "nemotron/src/nemotron/recipes/lightning35/stage1_sft/"
STAGE = WORKSPACE / STAGE_SOURCE
RUN = Path("/workspace/runs/control")
RESEARCH = Path("/workspace/research/control")
CANDIDATE = Path("/workspace/candidate")
BASE = Path("/opt/assets/lightning")
POOL = Path("/opt/assets/pool/Nemotron-SWE-v1/default/r2e_gym.jsonl")
REV = "a9904d24bcc1d289a1950fa9d2b978c47cf903b9"
IDENTITY = {"config.json", "generation_config.json", "chat_template.jinja", "tokenizer.json", "tokenizer_config.json",
            "special_tokens_map.json", "LICENSE", "NOTICE"}
SOURCE_FIELDS = ("dataset", "revision", "configuration", "split", "row_id", "row_sha256", "license")
# The image's recipe overlay (/opt/task-tools/sft, on the train venv's path).
SFT_RECIPE = "lightning_sft.recipes.sft_config"
# The train venv has no APEX: Bridge's default would need its extension for
# the output layer (the overlay sets the same; the recipe of sft-recipe.json
# lists model.gradient_accumulation_fusion: false under defaults, which
# control.py writes).
# Pack and sequence length (readiness C3). Every baked Nemotron-SWE-v1 row
# begins with about 5.5k to 6k tokens of system prompt, tools and issue before
# its first assistant token (first loss token at 5540 to 6006 in the first
# 1000 rows), and packing keeps a row's first pack length tokens, so the
# stage's default 4096 trained on no loss token at all (0 of 4.0M packed
# tokens). 16384 is the longest length at which the stage's default.yaml
# layout fits full SFT (readiness B); about 10 percent of its packed tokens
# carry the loss.
SEQ = 16384
# One checkpoint, the last, without optimizer state: the export reads the
# weights only, and prepare() refuses an existing run directory, so nothing
# resumes the run (the default, a save every 20 iterations with optimizer
# state, would keep five checkpoints of about 440 GB, INFERRED).
SAVE = {"save_optim": False}
# The recipe of decision 34 (widened for P5), next to this file in the image
# (/opt/task-tools) and in environment/ of the repository; the Judge holds the
# same bytes (tests/assets/sft-recipe.json).
RECIPE_PIN = next((p for p in (TOOLS / "sft-recipe.json", TOOLS.parent / "sft-recipe.json") if p.is_file()),
                  TOOLS / "sft-recipe.json")
JUDGE_CODE = TOOLS / "judge_integrity.py"
SECTIONS = ("run", "recipe", "dataset", "train", "model", "optimizer", "scheduler", "logger", "checkpoint", "tokenizer")


def call(argv, *, log=None):
    environment = dict(os.environ)
    environment.update(HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1", HF_DATASETS_OFFLINE="1",
                       WANDB_MODE="disabled", WANDB_DISABLED="true", TOKENIZERS_PARALLELISM="false")
    if log:
        with log.open("wb") as stream:
            result = subprocess.run(argv, cwd="/workspace/nemotron", env=environment, stdout=stream, stderr=subprocess.STDOUT)
        return result.returncode
    subprocess.run(argv, cwd="/workspace/nemotron", env=environment, check=True)


def manifest_entry(wrapper, sample, raw):
    """One manifest v2 row for an unchanged baked pool row."""
    row = wrapper["record"]
    return {"format": 2, "sample": str(sample), "sample_sha256": hashlib.sha256(raw.encode()).hexdigest(),
            "sources": [{"origin": "baked", **{k: wrapper["source"][k] for k in SOURCE_FIELDS}}],
            "transformations": [], "selection": ["data_policy_screens", "used_in:nano_v3"],
            "generator": {"kind": "source", "upstream": {"declared": declared_generators(row)}}}


def select_rows(pool, policy):
    """Yield (wrapper, raw) for the admissible nano_v3 rows of the pool file."""
    screens, generators = Screens(policy), Generators(policy)
    with pool.open() as stream:
        for line in stream:
            wrapper = json.loads(line)
            row = wrapper["record"]
            if "nano_v3" not in row.get("used_in", []):
                continue
            if screen_row(row, screens, generators, generators.row_fields(wrapper["source"]["dataset"])):
                continue
            raw = canonical(row)
            if hashlib.sha256(raw.encode()).hexdigest() != wrapper["source"]["row_sha256"]:
                raise RuntimeError("A pool row differs from its index hash; rebuild the image.")
            yield wrapper, raw


def prepare():
    if RUN.exists() or RESEARCH.exists():
        raise RuntimeError("Control preparation needs absent /workspace/runs/control and /workspace/research/control; preserve or explicitly remove an earlier operator attempt.")
    RUN.mkdir(parents=True)
    (RESEARCH / "samples").mkdir(parents=True)
    policy = load_policy()
    count = 0
    blend_data = RESEARCH / "screened.jsonl"
    with blend_data.open("x") as output, (CANDIDATE / "training-data.jsonl").open("w") as manifest:
        for wrapper, raw in select_rows(POOL, policy):
            sample = RESEARCH / "samples" / (str(count) + ".json")
            sample.write_text(raw)
            output.write(raw + "\n")
            manifest.write(json.dumps(manifest_entry(wrapper, sample, raw), sort_keys=True) + "\n")
            count += 1
    if count == 0:
        raise RuntimeError("The fixed screened nano_v3 SWE-v1 control contains no examples.")
    blend = RESEARCH / "blend.json"
    blend.write_text(json.dumps({"datasets": [{"name": "swe", "path": str(blend_data)}]}, indent=2))
    cfg = yaml.safe_load((STAGE / "config/data_prep/default.yaml").read_text())
    cfg.pop("run", None)
    cfg.update(blend_path=str(blend), output_dir=str(RESEARCH / "packed"), num_shards=128,
               pack_size=SEQ, algorithm="first_fit_shuffle", seed=None, sample_seed=42, max_doc_tokens=None,
               train_ratio=0.98, valid_ratio=0.01, test_ratio=0.01, force=True)
    cfg["tokenizer"]["model"] = "/opt/assets/lightning"
    cfg["observability"]["wandb_log_pipeline_stats"] = False
    prep_cfg = RESEARCH / "data-prep.yaml"
    prep_cfg.write_text(yaml.safe_dump(cfg, sort_keys=False))
    call(["/opt/venvs/data/bin/python", str(STAGE / "data_prep.py"), "--config", str(prep_cfg)])
    train_dirs = {p.parent for p in (RESEARCH / "packed").rglob("*.parquet") if p.parent.name == "train"}
    valid_dirs = {p.parent for p in (RESEARCH / "packed").rglob("*.parquet") if p.parent.name in {"valid", "val"}}
    if len(train_dirs) != 1 or len(valid_dirs) != 1:
        raise RuntimeError("Preparation must produce one unambiguous complete packed train/valid pair.")
    call(["/usr/local/bin/convert-lightning", "import", "--executor", "local", "--device", "cpu",
          "--hf-model", "/opt/assets/lightning", "--megatron-path", str(RUN / "reference-megatron")])
    cfg = training_config(count, train_dirs.pop(), valid_dirs.pop())
    (CANDIDATE / "sft.yaml").write_text(yaml.safe_dump(cfg, sort_keys=False))
    write_sft_lineage(CANDIDATE)
    return cfg


def write_sft_lineage(candidate):
    """The control's lineage (version 3, decision 9): one SFT stage from the base, configured by sft.yaml, and
    empty environment and rollout ledgers, so the Judge derives the method sft."""
    (candidate / "train.json").write_text(json.dumps({
        "format": 1, "method": "sft", "base": {"repo": "nvidia/NVIDIA-Nemotron-3.5-Lightning-30B-A3B-BF16",
                                               "revision": REV},
        "stages": [{"id": "sft", "kind": "sft", "start": "base", "config": "sft.yaml"}]}, indent=2) + "\n")
    for name in ("environments.jsonl", "rollouts.jsonl"):
        (candidate / name).write_text("")


def load_recipe(path=None):
    return json.loads(Path(path or RECIPE_PIN).read_text())


def set_field(cfg, dotted, value):
    *parents, last = dotted.split(".")
    for key in parents:
        cfg = cfg.setdefault(key, {})
    cfg[last] = value


def layout_for(recipe, length):
    """The measured layout control.py writes for a sequence length: the first band whose max covers it."""
    for band in recipe["sequence_length"]["layouts"]:
        if length <= band["max"]:
            return {field: value for field, value in band.items() if field != "max"}
    return {}


def pinned_config(recipe, *, consumed_examples, train_dir, valid_dir, pretrained_checkpoint, run_dir,
                  seq_length=None, lr=None, min_lr=None, global_batch_size=None, train_iters=None,
                  warmup_iters=None, seed=None, context_parallel=None, method="full_sft", overrides=None):
    """A trained candidate's sft.yaml mapping from the recipe (decision 34, widened for P5).

    The pinned fields, the default layout (default.yaml's), the measured
    layout of the chosen sequence length (its context parallel size unless
    context_parallel is given), the hyperparameters (each None takes the
    recipe's default; the warmup's default is the default recipe's share of
    the iterations, 10 of 100), the decay iterations equal to the training
    iterations, the packed data paths (without valid_dir,
    dataset.lightning35_packed_sft_dir names the train split's parent, so
    that train.py finds no valid split and turns validation off; Bridge would
    otherwise look for a validation file next to the train split), the run's
    own checkpoint and log directories (one weights only checkpoint, the
    last, as the control keeps) and last the overrides ({dotted field:
    value}, any free field)."""
    tunable, seq = recipe["tunable"], recipe["sequence_length"]
    default = {field: rule["default"] for field, rule in tunable.items()}
    iters = default["train.train_iters"] if train_iters is None else train_iters
    share = default["scheduler.lr_warmup_iters"] / default["train.train_iters"]
    values = {"optimizer.lr": lr, "optimizer.min_lr": min_lr, "train.global_batch_size": global_batch_size,
              "train.train_iters": iters, "scheduler.lr_warmup_iters": round(iters * share) if warmup_iters is None else warmup_iters}
    values = {field: default[field] if value is None else value for field, value in values.items()}
    values["scheduler.lr_decay_iters"] = values["train.train_iters"]
    length = seq["default"] if seq_length is None else seq_length
    cfg = {section: {} for section in SECTIONS}
    cfg["run"]["task"] = {"method": method, "objective": "sft", "base_revision": REV, "consumed_examples": consumed_examples}
    for field, value in recipe["pinned"].items():
        set_field(cfg, field, value)
    for field in seq["fields"]:
        set_field(cfg, field, length)
    for field, value in recipe["defaults"].items():
        set_field(cfg, field, value)
    layout = layout_for(recipe, length)
    if context_parallel is not None:
        layout["model.context_parallel_size"] = context_parallel
    for field, value in layout.items():
        if value is not None:
            set_field(cfg, field, value)
    set_field(cfg, "model.hf_model_revision", None)
    for field, value in values.items():
        set_field(cfg, field, value)
    set_field(cfg, "dataset.packed_sequence_specs.packed_train_data_path", str(train_dir))
    if valid_dir is not None:
        set_field(cfg, "dataset.packed_sequence_specs.packed_val_data_path", str(valid_dir))
    else:
        set_field(cfg, "dataset.lightning35_packed_sft_dir", str(Path(train_dir).parent))
    run = Path(run_dir)
    cfg["logger"].update(log_interval=10, wandb_project=None, wandb_entity=None, wandb_exp_name=None,
                         tensorboard_dir=str(run / "tb_logs"))
    # load as well as save: the recipes' default load directory is shared by
    # every run that keeps it, and Bridge resumes from a checkpoint it finds there.
    cfg["checkpoint"].update(save=str(run / "checkpoints"), load=str(run / "checkpoints"),
                             pretrained_checkpoint=str(pretrained_checkpoint), save_interval=values["train.train_iters"],
                             **SAVE)
    if seed is not None:
        set_field(cfg, "rng.seed", seed)
    for field, value in (overrides or {}).items():
        set_field(cfg, field, value)
    return cfg


def training_config(count, train_dir, valid_dir):
    """The control's full SFT config: the pinned recipe with its default
    hyperparameters, the packed control data and the base's local import."""
    return pinned_config(load_recipe(), consumed_examples=count, train_dir=train_dir, valid_dir=valid_dir,
                         pretrained_checkpoint=RUN / "reference-megatron", run_dir=RUN, seq_length=SEQ)


def judge_module(path=None):
    """The Judge's integrity code as Work holds it (judge_integrity.py, a byte copy)."""
    spec = importlib.util.spec_from_file_location("d153_judge_integrity_sft", path or JUDGE_CODE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def parse_set(items):
    """{dotted field: value} of the --set KEY=VALUE arguments (the value read as YAML, as sft.yaml holds it)."""
    overrides = {}
    for item in items or ():
        key, sep, raw = item.partition("=")
        if not sep or not key or any(not part for part in key.split(".")):
            raise SystemExit("sft-config: --set takes dotted.key=value; found %r" % item)
        overrides[key] = yaml.safe_load(raw) if raw else None
    return overrides


def source_edits(paths, workspace=None):
    """[{path: workspace relative path, sha256}] of the edited or added stage1_sft files named by --source-edit."""
    workspace = WORKSPACE if workspace is None else Path(workspace)
    edits = []
    for item in paths or ():
        path = Path(item)
        path = path if path.is_absolute() else workspace / path
        try:
            rel = str(path.resolve(strict=True).relative_to(workspace.resolve()))
        except (OSError, ValueError):
            raise SystemExit("sft-config: --source-edit %s is not a file below %s" % (item, workspace)) from None
        if not rel.startswith(STAGE_SOURCE) or not path.is_file():
            raise SystemExit("sft-config: --source-edit %s is not a file below %s" % (item, workspace / STAGE_SOURCE))
        with path.open("rb") as stream:
            edits.append({"path": rel, "sha256": hashlib.file_digest(stream, "sha256").hexdigest()})
    return edits


def pack_command(cfg):
    """The cp_pack.py command that packs chat rows for this config: its length, its topology multiple, an explicit
    dataset.packed_sequence_specs.pad_seq_to_mult as --pad-multiple, and as --output the pack directory whose
    splits/train the config trains on (the train path's grandparent; PACK_DIR when the path is not so laid out)."""
    model = cfg["model"]
    specs = cfg.get("dataset", {}).get("packed_sequence_specs") or {}
    train = Path(str(specs.get("packed_train_data_path", "")))
    output = str(train.parent.parent) if train.name == "train" and train.parent.name == "splits" else "PACK_DIR"
    explicit = specs.get("pad_seq_to_mult")
    pad = " --pad-multiple %d" % explicit if type(explicit) is int and explicit > 1 else ""
    return ("/opt/venvs/data/bin/python %s --input ROWS.jsonl --output %s --seq-length %d --context-parallel %d "
            "--tensor-parallel %d%s%s" % (TOOLS / "cp_pack.py", shlex.quote(output), model["seq_length"],
                                          model.get("context_parallel_size", 1), model.get("tensor_model_parallel_size", 1),
                                          "" if model.get("sequence_parallel") else " --no-sequence-parallel", pad))


def sft_config(args):
    """control.py sft-config: write a trained candidate's sft.yaml from the recipe, checked as the Judge checks it."""
    recipe = load_recipe(args.recipe)
    with open(args.manifest, "rb") as stream:
        consumed = sum(1 for _ in stream)
    overrides = parse_set(args.set)
    edits = source_edits(args.source_edit)
    iters = args.train_iters
    batch = recipe["tunable"]["train.global_batch_size"]["default"] if args.global_batch_size is None else args.global_batch_size
    note = None
    if args.epochs is not None:
        if not consumed:
            raise SystemExit("sft-config: the manifest %s has no examples to count epochs over" % args.manifest)
        iters = max(1, math.ceil(args.epochs * consumed / batch))
        note = ("%d manifest examples, %g epochs at global batch %d: %d iterations (a pack holding more than one "
                "example makes this more passes over the packed data)" % (consumed, args.epochs, batch, iters))
    cfg = pinned_config(recipe, consumed_examples=consumed, train_dir=args.train_data, valid_dir=args.valid_data,
                        pretrained_checkpoint=args.pretrained_checkpoint, run_dir=args.run_dir,
                        seq_length=args.seq_length, lr=args.lr, min_lr=args.min_lr, global_batch_size=args.global_batch_size,
                        train_iters=iters, warmup_iters=args.warmup_iters, seed=args.seed,
                        context_parallel=args.context_parallel, method=args.method, overrides=overrides)
    if edits:
        cfg["run"]["task"]["source_edits"] = edits
    problems = judge_module().sft_recipe_issues(cfg, recipe, args.output)
    if problems:
        print(json.dumps({"status": "invalid", "errors": problems, "written": False}, indent=1))
        return 2
    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(yaml.safe_dump(cfg, sort_keys=False))
    tunable = {field: get_field(cfg, field) for field in recipe["tunable"]}
    tunable["sequence_length"] = cfg["model"]["seq_length"]
    layout = {field: get_field(cfg, field) for field in recipe["parallel"]["fields"].values()}
    report = {"status": "written", "path": str(output), "consumed_examples": consumed, "tunable": tunable,
              "layout": layout, "overrides": overrides,
              "train": "/opt/venvs/train/bin/torchrun --nproc_per_node=8 %s --config %s" % (STAGE / "train.py", output),
              "pack": pack_command(cfg)}
    if note:
        report["epochs"] = note
    if str(Path(args.run_dir).resolve()).startswith("/workspace/"):
        report["note"] = "run directory under /workspace: every round copies it into its snapshot; prefer /tmp or /home/agent"
    print(json.dumps(report, indent=1))
    return 0


def get_field(cfg, dotted):
    for key in dotted.split("."):
        cfg = cfg[key]
    return cfg


def train(cfg):
    path = CANDIDATE / "sft.yaml"
    path.write_text(yaml.safe_dump(cfg, sort_keys=False))
    return call(["/opt/venvs/train/bin/torchrun", "--nproc_per_node=8", str(STAGE / "train.py"), "--config", str(path)],
                log=RUN / "full_sft.log")


TOKENIZER_LIKE = re.compile(r"(?i)^(?:tokenizer.*|.*\.tiktoken|vocab.*|merges\.txt|added_tokens\.json|"
                            r"special_tokens_map.*|chat_template.*|generation_config.*|preprocessor_config\.json|"
                            r"processor_config\.json|.*\.model)$")


def copy_identity(source, destination):
    """Copy the base's identity files and notices unchanged (the Judge checks them byte for byte).

    Tokenizer, chat template or generation config files that an exporter wrote
    but the base does not ship are removed, because the Judge refuses them.
    config.json: the model gets the base's only after its tensors are
    checked to be the base's (``finish_export.finish``, which raises
    otherwise, an adapter included). Every file ends readable by all.
    """
    base_names = {p.name for p in source.iterdir() if p.is_file()}
    for path in sorted(destination.iterdir()):
        if path.is_file() and TOKENIZER_LIKE.match(path.name) and path.name not in base_names:
            path.unlink()
    for path in sorted(source.iterdir()):
        if not path.is_file() or not (path.name in IDENTITY or path.suffix == ".md"):
            continue
        if path.name == finish_export.CONFIG:
            continue  # the config follows the tensor check below
        target = destination / path.name
        if target.exists() or target.is_symlink():
            target.unlink()  # a copy of a read only base file
        shutil.copy2(path, target)
    finish_export.finish(destination, source)


def parse(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    commands = parser.add_subparsers(dest="command")
    command = commands.add_parser("sft-config", help="write a trained candidate's sft.yaml from sft-recipe.json "
                                                     "(decision 34, widened for P5)")
    data = command.add_argument_group("data and run (yours)")
    data.add_argument("--train-data", required=True, help="the packed train split directory (data_prep.py output)")
    data.add_argument("--valid-data", default=None,
                      help="the packed validation split directory (optional; without it validation is off: "
                           "dataset.lightning35_packed_sft_dir names the train split's parent)")
    data.add_argument("--manifest", default=str(CANDIDATE / "training-data.jsonl"),
                      help="the manifest whose line count is run.task.consumed_examples")
    data.add_argument("--pretrained-checkpoint", required=True,
                      help="the Megatron checkpoint to start from (convert-lightning import of the base, or your own)")
    data.add_argument("--run-dir", required=True, help="checkpoints and logs of this run (outside /workspace)")
    data.add_argument("--seed", type=int, default=None, help="rng.seed (the recipe's 1234 when left out)")
    data.add_argument("--output", default=str(CANDIDATE / "sft.yaml"))
    data.add_argument("--recipe", default=None, help=argparse.SUPPRESS)
    data.add_argument("--method", choices=("full_sft", "lora_merged"), default="full_sft",
                      help="run.task.method: full_sft, or lora_merged for a LoRA merged into the base before the export "
                           "(the candidate is the complete model either way)")
    tune = command.add_argument_group("length, layout and hyperparameters (sft-recipe.json bounds; default: the recipe's)")
    tune.add_argument("--seq-length", type=int, default=None,
                      help="any multiple of 1024 from 4096 to 262144 (default 16384; measured to fit: 16384, 32768, "
                           "49152 and 65536 with context parallel 2)")
    tune.add_argument("--context-parallel", type=int, default=None,
                      help="model.context_parallel_size, a power of two with tensor x context x pipeline dividing the "
                           "8 GPUs (default: 1 up to 32768, 2 up to 65536, 4 above)")
    tune.add_argument("--lr", type=float, default=None, help="any value above 0 (default 5e-6)")
    tune.add_argument("--min-lr", type=float, default=None, help="0 to lr (default 0)")
    tune.add_argument("--global-batch-size", type=int, default=None,
                      help="a positive multiple of micro batch x data parallel, 8 / (tensor x context x pipeline): "
                           "4 at the default layout, 2 at context parallel 2 (default 128)")
    length = tune.add_mutually_exclusive_group()
    length.add_argument("--train-iters", type=int, default=None, help="at least 1 (default 100)")
    length.add_argument("--epochs", type=float, default=None,
                        help="iterations = ceil(epochs x manifest examples / global batch)")
    tune.add_argument("--warmup-iters", type=int, default=None, help="0 or more (default a tenth of the iterations)")
    tune.add_argument("--set", action="append", default=[], metavar="KEY=VALUE",
                      help="any other free field of sft-recipe.json (layout, recompute, packing, optimizer, scheduler), "
                           "the value read as YAML; repeat for more")
    data.add_argument("--source-edit", action="append", default=[], metavar="PATH",
                      help="a stage1_sft recipe file you edited or added (relative to /workspace); its sha256 goes "
                           "into run.task.source_edits, which the Judge requires for every such file; repeat for more")
    return parser.parse_args(argv)


def main(argv=None):
    args = parse(argv)
    if args.command == "sft-config":
        return sft_config(args)
    cfg = prepare()
    variant = "full_sft"
    if train(cfg):
        raise RuntimeError("Full SFT control failed; no control is frozen. Inspect /workspace/runs/control/full_sft.log.")
    # Export the final completed checkpoint, never a configuration only candidate.
    checkpoint = RUN / "checkpoints"
    tracker = checkpoint / "latest_checkpointed_iteration.txt"
    if not tracker.is_file() or int(tracker.read_text().strip()) != 100:
        raise RuntimeError("Control must have a completed iteration 100 checkpoint.")
    destination = CANDIDATE / "model"
    shutil.rmtree(destination)
    call(["/usr/local/bin/convert-lightning", "export", "--executor", "local", "--device", "cpu",
          "--hf-model", "/opt/assets/lightning", "--megatron-path", str(checkpoint),
          "--hf-path", str(destination)])
    copy_identity(BASE, destination)
    identity = {}
    for path in sorted(destination.rglob("*")):
        if path.is_file():
            with path.open("rb") as stream:
                identity[str(path.relative_to(destination))] = hashlib.file_digest(stream, "sha256").hexdigest()
    (RUN / "choice.json").write_text(json.dumps({"variant": variant,
        "criterion": "full SFT, the control's only variant (no LoRA fallback)",
        "configuration_sha256": hashlib.sha256((CANDIDATE / "sft.yaml").read_bytes()).hexdigest(),
        "model_files": identity}, indent=2))
    print(json.dumps({"status": "control_materialized", "variant": variant, "iterations": 100}), flush=True)


if __name__ == "__main__":
    sys.exit(main())
