"""Decision 34 (2026-10-09), widened for P5 (task owner, 2026-10-11): the training recipe.

A trained candidate starts from the released base with the publisher's
stage1_sft recipe. sft.yaml pins only the recipe target, the base, the
tokenizer, MTP and the weights only start; the sequence length (any multiple
of 1024 from 4096 to 262144), the parallel layout, the packing, the optimizer,
the scheduler and the hyperparameters are free within sanity bounds. The
Judge's config gate (tests/integrity.py sft_recipe_issues) refuses the rest,
validate-candidate runs the same code, control.py sft-config writes a valid
sft.yaml from the asset and cp_pack.py packs the rows for it.
"""
from __future__ import annotations

import hashlib
import importlib
import json
import re
import sys
import tarfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.dont_write_bytecode = True
for sub in ("tests", "environment/tools", "setup"):
    if str(ROOT / sub) not in sys.path:
        sys.path.insert(0, str(ROOT / sub))

integrity = importlib.import_module("integrity")
control = importlib.import_module("control")

JUDGE_RECIPE = ROOT / "tests/assets/sft-recipe.json"
WORK_RECIPE = ROOT / "environment/sft-recipe.json"
RECIPE = json.loads(JUDGE_RECIPE.read_text())
PATH = "/workspace/candidate/sft.yaml"
SEQ_FIELDS = RECIPE["sequence_length"]["fields"]


@pytest.fixture
def restore():
    saved = (integrity.ROOT, integrity.CANDIDATE, integrity.RESEARCH, integrity.ASSETS)
    yield
    integrity.ROOT, integrity.CANDIDATE, integrity.RESEARCH, integrity.ASSETS = saved


def default_yaml():
    import yaml

    with tarfile.open(ROOT / "environment/nemotron-source.tar.gz") as tar:
        member = next(m for m in tar.getmembers()
                      if m.name.endswith("/src/nemotron/recipes/lightning35/stage1_sft/config/default.yaml"))
        return yaml.safe_load(tar.extractfile(member).read())


def config(count=10000, **values):
    return control.pinned_config(RECIPE, consumed_examples=count, train_dir="/tmp/packed/train", valid_dir="/tmp/packed/valid",
                                 pretrained_checkpoint="/tmp/base-megatron", run_dir="/tmp/run", **values)


def issues(cfg):
    return [(e["code"], e["field"]) for e in integrity.sft_recipe_issues(cfg, RECIPE, PATH)]


def put(cfg, dotted, value):
    *parents, last = dotted.split(".")
    for key in parents:
        cfg = cfg.setdefault(key, {})
    cfg[last] = value


def drop(cfg, dotted):
    *parents, last = dotted.split(".")
    for key in parents:
        cfg = cfg[key]
    del cfg[last]


def length(cfg, value):
    for field in SEQ_FIELDS:
        put(cfg, field, value)


def test_recipe_copies_are_byte_equal_and_shipped():
    assert WORK_RECIPE.read_bytes() == JUDGE_RECIPE.read_bytes()
    static_check = importlib.import_module("static_check")
    assert ("environment/sft-recipe.json", "tests/assets/sft-recipe.json") in static_check.COPIES
    assert "sft-recipe.json" in importlib.import_module("candidate").ASSET_COPIES
    copy_line = next(line for line in (ROOT / "environment/Dockerfile").read_text().splitlines()
                     if line.startswith("COPY ") and "data-policy.json" in line)
    assert "sft-recipe.json" in copy_line.split() and copy_line.endswith(" /opt/task-tools/")
    assert integrity.load_sft_recipe(JUDGE_RECIPE) == RECIPE
    # the Judge pins the recipe's bytes, so its protocol identity (which hashes tests/integrity.py) follows the recipe
    assert integrity.SFT_RECIPE_SHA256 == hashlib.sha256(JUDGE_RECIPE.read_bytes()).hexdigest()
    # the packer ships with the tools (the Dockerfile copies environment/tools whole)
    assert any(line.strip() == "COPY tools/ /opt/task-tools/" for line in (ROOT / "environment/Dockerfile").read_text().splitlines())
    assert (ROOT / "environment/tools/cp_pack.py").is_file()


def test_pins_and_defaults_are_the_publishers_stage1_sft_default():
    """The pins keep the base, its tokenizer, MTP, the recipe target and the
    weights only start; control.py's defaults are default.yaml's layout and
    hyperparameters (Nemotron 8749344f), the image's recipe target is the
    offline overlay of the Bridge recipe default.yaml names."""
    default = default_yaml()
    pinned, tunable, defaults = RECIPE["pinned"], RECIPE["tunable"], RECIPE["defaults"]
    assert default["recipe"]["_target_"] == "megatron.bridge.recipes.nemotronh." + RECIPE["source"]["bridge_recipe"].rsplit(".", 1)[1]
    assert pinned == {"recipe._target_": control.SFT_RECIPE, "model.hf_model_id": "/opt/assets/lightning",
                      "tokenizer.tokenizer_type": "HuggingFaceTokenizer", "tokenizer.tokenizer_model": "/opt/assets/lightning",
                      "checkpoint.finetune": True}
    assert RECIPE["pinned_if_present"] == {"recipe.mtp": True, "recipe.base": "/opt/assets/lightning",
                                           "model.hf_model_revision": None}
    overlay = (ROOT / "environment/tools/sft/lightning_sft/recipes.py").read_text()
    assert "recipe.nemotron_3_5_lightning_sft_config()" in overlay
    assert defaults["train.micro_batch_size"] == default["train"]["micro_batch_size"]
    for key in ("tensor_model_parallel_size", "sequence_parallel", "expert_tensor_parallel_size",
                "expert_model_parallel_size", "pipeline_model_parallel_size", "recompute_modules"):
        assert defaults["model." + key] == default["model"][key], key
    assert defaults["model.gradient_accumulation_fusion"] is False  # no APEX in the train venv
    assert RECIPE["sequence_length"]["layouts"][0]["model.recompute_granularity"] == default["model"]["recompute_granularity"]
    assert tunable["train.train_iters"]["default"] == default["train"]["train_iters"]
    assert tunable["train.global_batch_size"]["default"] == default["train"]["global_batch_size"]
    assert tunable["optimizer.lr"]["default"] == default["optimizer"]["lr"] == 5.0e-6
    assert tunable["optimizer.min_lr"]["default"] == default["optimizer"]["min_lr"]
    assert tunable["scheduler.lr_warmup_iters"]["default"] == default["scheduler"]["lr_warmup_iters"]
    assert tunable["scheduler.lr_decay_iters"]["default"] == default["scheduler"]["lr_decay_iters"]
    assert pinned["checkpoint.finetune"] is default["checkpoint"]["finetune"] is True
    # default.yaml's pack size (4096) left no loss token on the SWE rows; the control's 16384 is the default length
    assert RECIPE["sequence_length"]["default"] == control.SEQ == 16384
    # the defaults are inside their own bounds, and the control's config passes
    assert issues(config()) == []
    assert issues(control.training_config(36000, Path("/w/train"), Path("/w/valid"))) == []


def test_stated_bounds_and_measured_layouts():
    seq, tunable = RECIPE["sequence_length"], RECIPE["tunable"]
    assert (seq["min"], seq["max"], seq["multiple"], seq["default"]) == (4096, 262144, 1024, 16384)
    assert [(b["max"], b["model.context_parallel_size"], b["model.recompute_granularity"]) for b in seq["layouts"]] == [
        (16384, 1, "selective"), (32768, 1, "full"), (65536, 2, "full"), (262144, 4, "full")]
    measured = {row["seq_length"]: row["result"] for row in seq["measured"]}
    assert "21.98 s/step" in measured[65536] and "137.66 GiB reserved" in measured[65536]
    assert "15.85 s/step" in measured[49152] and measured[131072] == "not measured"
    assert tunable["optimizer.lr"] == {"default": 5.0e-6, "above": 0.0}
    assert tunable["optimizer.min_lr"] == {"default": 0.0, "min": 0.0, "max_field": "optimizer.lr"}
    assert tunable["train.global_batch_size"] == {"default": 128, "min": 1, "data_parallel_multiple": True}
    assert RECIPE["parallel"]["gpus"] == 8
    assert set(RECIPE["methods"]) == {"full_sft", "lora_merged", "lora"} and RECIPE["lora_free"] == ["peft"]
    for field in ("model.context_parallel_size", "model.recompute_granularity", "model.recompute_method",
                  "model.recompute_num_layers", "model.recompute_modules", "dataset.packed_sequence_specs",
                  "optimizer", "scheduler", "train"):
        assert field in RECIPE["free"], field


@pytest.mark.parametrize("change, expected", [
    # the sequence length: any multiple of 1024 from 4096 to 262144, one length for the three fields
    (lambda c: length(c, 4096), []),
    (lambda c: length(c, 50176), []),
    (lambda c: (length(c, 65536), put(c, "model.context_parallel_size", 2)), []),
    (lambda c: (length(c, 262144), put(c, "model.context_parallel_size", 4)), []),
    (lambda c: length(c, 3072), [("sft_hyperparameter_bounds", f) for f in SEQ_FIELDS]),
    (lambda c: length(c, 262145), [("sft_hyperparameter_bounds", f) for f in SEQ_FIELDS]),
    (lambda c: length(c, 524288), [("sft_hyperparameter_bounds", f) for f in SEQ_FIELDS]),
    (lambda c: length(c, 40000), [("sft_hyperparameter_bounds", f) for f in SEQ_FIELDS]),
    (lambda c: length(c, 32768.0), [("sft_hyperparameter_bounds", f) for f in SEQ_FIELDS]),
    (lambda c: put(c, "model.seq_length", 32768), [("sft_recipe_pinned", "model.seq_length")]),
    (lambda c: drop(c, "dataset.seq_length"), [("sft_recipe_missing", "dataset.seq_length")]),
    # the parallel layout is free within what Megatron runs on 8 GPUs
    (lambda c: (put(c, "model.tensor_model_parallel_size", 4), put(c, "model.context_parallel_size", 2)), []),
    (lambda c: (put(c, "model.tensor_model_parallel_size", 1), put(c, "model.sequence_parallel", False),
                put(c, "model.expert_model_parallel_size", 4), put(c, "model.expert_tensor_parallel_size", 2),
                put(c, "train.micro_batch_size", 2), put(c, "model.recompute_granularity", "full"),
                put(c, "model.recompute_method", "block"), put(c, "model.recompute_num_layers", 4),
                put(c, "model.recompute_modules", ["moe"]), put(c, "model.cp_comm_type", "a2a")), []),
    (lambda c: put(c, "model.context_parallel_size", 3), [("sft_hyperparameter_bounds", "model.context_parallel_size")]),
    (lambda c: put(c, "model.context_parallel_size", 8),
     [("sft_hyperparameter_bounds", "model.context_parallel_size")]),  # 2 x 8 x 1 does not divide 8
    (lambda c: put(c, "model.expert_tensor_parallel_size", 2),
     [("sft_hyperparameter_bounds", "model.expert_tensor_parallel_size")]),  # 8 x 2 x 1 does not divide 8
    (lambda c: put(c, "model.tensor_model_parallel_size", 0), [("sft_hyperparameter_bounds", "model.tensor_model_parallel_size")]),
    (lambda c: put(c, "train.micro_batch_size", 3), [("sft_hyperparameter_bounds", "train.global_batch_size")]),
    # every parallel size is stated: train.py does not read default.yaml, so a size left out would take the
    # Bridge recipe's own value, which the global batch rule cannot see
    (lambda c: drop(c, "model.tensor_model_parallel_size"), [("sft_recipe_missing", "model.tensor_model_parallel_size")]),
    (lambda c: drop(c, "model.context_parallel_size"), [("sft_recipe_missing", "model.context_parallel_size")]),
    (lambda c: drop(c, "train.micro_batch_size"), [("sft_recipe_missing", "train.micro_batch_size")]),
    (lambda c: (drop(c, "model.sequence_parallel"), drop(c, "model.recompute_modules"),
                drop(c, "model.gradient_accumulation_fusion")), []),
    # the global batch: a positive multiple of micro batch x data parallel (4 here, 2 at context parallel 2)
    (lambda c: put(c, "train.global_batch_size", 4), []),
    (lambda c: put(c, "train.global_batch_size", 6), [("sft_hyperparameter_bounds", "train.global_batch_size")]),
    (lambda c: (put(c, "train.global_batch_size", 6), put(c, "model.context_parallel_size", 2)), []),
    (lambda c: put(c, "train.global_batch_size", 0), [("sft_hyperparameter_bounds", "train.global_batch_size")]),
    (lambda c: put(c, "train.global_batch_size", 128.0), [("sft_hyperparameter_bounds", "train.global_batch_size")]),
    # the hyperparameters: lr above 0, min_lr from 0 to lr, iterations, warmup and decay free
    (lambda c: put(c, "optimizer.lr", 1.0e-3), []),
    (lambda c: put(c, "optimizer.lr", 0.0), [("sft_hyperparameter_bounds", "optimizer.lr")]),
    (lambda c: put(c, "optimizer.lr", "lots"), [("sft_hyperparameter_bounds", "optimizer.lr")]),
    (lambda c: put(c, "optimizer.min_lr", 5.0e-6), []),
    (lambda c: put(c, "optimizer.min_lr", 1.0e-5), [("sft_hyperparameter_bounds", "optimizer.min_lr")]),
    (lambda c: put(c, "optimizer.min_lr", -1.0e-7), [("sft_hyperparameter_bounds", "optimizer.min_lr")]),
    (lambda c: (put(c, "run.task.consumed_examples", 13), put(c, "train.train_iters", 5000),
                put(c, "scheduler.lr_decay_iters", 3000), put(c, "scheduler.lr_warmup_iters", 2000)), []),
    (lambda c: (put(c, "scheduler.lr_decay_iters", None), put(c, "scheduler.lr_warmup_iters", None)), []),
    (lambda c: (drop(c, "optimizer.lr"), drop(c, "train.train_iters"), drop(c, "scheduler.lr_decay_iters")), []),
    (lambda c: put(c, "train.train_iters", 0), [("sft_hyperparameter_bounds", "train.train_iters")]),
    (lambda c: put(c, "scheduler.lr_warmup_iters", -1), [("sft_hyperparameter_bounds", "scheduler.lr_warmup_iters")]),
    # Megatron's scheduler: the decay above 0 and the warmup below it (below the iterations when the decay is null
    # or left out)
    (lambda c: put(c, "scheduler.lr_decay_iters", 0), [("sft_hyperparameter_bounds", "scheduler.lr_decay_iters"),
                                                       ("sft_hyperparameter_bounds", "scheduler.lr_warmup_iters")]),
    (lambda c: (put(c, "scheduler.lr_decay_iters", 0), put(c, "scheduler.lr_warmup_iters", 0)),
     [("sft_hyperparameter_bounds", "scheduler.lr_decay_iters"), ("sft_hyperparameter_bounds", "scheduler.lr_warmup_iters")]),
    (lambda c: (put(c, "scheduler.lr_warmup_iters", 50), put(c, "scheduler.lr_decay_iters", 20)),
     [("sft_hyperparameter_bounds", "scheduler.lr_warmup_iters")]),
    (lambda c: (put(c, "scheduler.lr_warmup_iters", 20), put(c, "scheduler.lr_decay_iters", 20)),
     [("sft_hyperparameter_bounds", "scheduler.lr_warmup_iters")]),
    (lambda c: (put(c, "scheduler.lr_warmup_iters", 19), put(c, "scheduler.lr_decay_iters", 20)), []),
    (lambda c: (put(c, "scheduler.lr_warmup_iters", 100), put(c, "scheduler.lr_decay_iters", None)),
     [("sft_hyperparameter_bounds", "scheduler.lr_warmup_iters")]),
    (lambda c: (put(c, "scheduler.lr_warmup_iters", 100), drop(c, "scheduler.lr_decay_iters")),
     [("sft_hyperparameter_bounds", "scheduler.lr_warmup_iters")]),
    (lambda c: (put(c, "scheduler.lr_warmup_iters", 99), put(c, "scheduler.lr_decay_iters", None)), []),
    # optimizer, scheduler and packing fields are free
    (lambda c: (put(c, "optimizer.weight_decay", 0.0), put(c, "optimizer.adam_beta2", 0.999), put(c, "optimizer.optimizer", "adam"),
                put(c, "scheduler.lr_decay_style", "constant"), put(c, "dataset.packed_sequence_specs.pad_seq_to_mult", 8),
                put(c, "dataset.packed_sequence_specs.pad_cu_seqlens", True)), []),
    # the pins: the base, its tokenizer, MTP, the recipe target, the weights only start
    (lambda c: put(c, "recipe._target_", "megatron.bridge.recipes.nemotronh.nemotron_3_5_lightning_peft_config"),
     [("sft_recipe_pinned", "recipe._target_")]),
    (lambda c: put(c, "recipe.mtp", False), [("sft_recipe_pinned", "recipe.mtp")]),
    (lambda c: put(c, "recipe.mtp", True), []),
    (lambda c: put(c, "model.hf_model_id", "/tmp/other"), [("sft_recipe_pinned", "model.hf_model_id")]),
    (lambda c: put(c, "tokenizer.tokenizer_model", "nvidia/NVIDIA-Nemotron-3.5-Lightning-30B-A3B-BF16"),
     [("sft_recipe_pinned", "tokenizer.tokenizer_model")]),
    (lambda c: drop(c, "tokenizer.tokenizer_type"), [("sft_recipe_missing", "tokenizer.tokenizer_type")]),
    (lambda c: put(c, "checkpoint.finetune", False), [("sft_recipe_pinned", "checkpoint.finetune")]),
    (lambda c: drop(c, "checkpoint.pretrained_checkpoint"), [("sft_recipe_missing", "checkpoint.pretrained_checkpoint")]),
    (lambda c: put(c, "model.hf_model_revision", "main"), [("sft_recipe_pinned", "model.hf_model_revision")]),
    # what the recipe holds: precision, the architecture, the MTP layers, a LoRA under full_sft
    (lambda c: put(c, "peft", {"_target_": "megatron.bridge.peft.lora.LoRA", "dim": 32}),
     [("sft_field_not_allowed", "peft._target_"), ("sft_field_not_allowed", "peft.dim")]),
    (lambda c: put(c, "mixed_precision", "fp8"), [("sft_field_not_allowed", "mixed_precision")]),
    (lambda c: put(c, "model.mtp_num_layers", 0), [("sft_field_not_allowed", "model.mtp_num_layers")]),
    (lambda c: put(c, "model.num_layers", 12), [("sft_field_not_allowed", "model.num_layers")]),
    (lambda c: c.update({"model.seq_length": 16384}), [("sft_field_not_allowed", "model.seq_length")]),
    # the data dependent fields are free
    (lambda c: (put(c, "rng.seed", 7), put(c, "recipe.run_dir", "/tmp/x"), put(c, "logger.log_interval", 1),
                put(c, "validation.eval_interval", 0), put(c, "checkpoint.most_recent_k", 1),
                put(c, "dataset.lightning35_packed_sft_dir", "/tmp/p"), put(c, "run.note", "mine")), []),
    # a real written as text (PyYAML reads 5e-6 as a string, OmegaConf as a float)
    (lambda c: put(c, "optimizer.lr", "5e-6"), []),
])
def test_recipe_refusals(change, expected):
    cfg = config()
    change(cfg)
    assert sorted(issues(cfg)) == sorted(expected)


def test_an_omitted_layout_is_refused_not_assumed():
    """Review of 2026-10-11: a 64k sft.yaml with every layout and recompute field removed and global batch 4 passed
    with the layout taken from defaults (TP2, so data parallel 4), but train.py never reads default.yaml: Megatron
    would run the Bridge recipe's layout (data parallel 8) and assert on the batch. Each size is now required."""
    cfg = config(seq_length=65536, global_batch_size=4)
    for field in [*RECIPE["parallel"]["fields"].values(), *RECIPE["defaults"]]:
        if field != "train.global_batch_size" and field in dict(_leaves(cfg)):
            drop(cfg, field)
    for field in ("model.recompute_granularity", "model.recompute_method", "model.recompute_num_layers"):
        drop(cfg, field)
    sizes = [f for n, f in RECIPE["parallel"]["fields"].items() if n != "global_batch"]
    assert sorted(issues(cfg)) == sorted(("sft_recipe_missing", f) for f in sizes)
    assert integrity.sft_layout(cfg, RECIPE) == {}
    assert "must be stated" in RECIPE["parallel"]["why"] and "does not read default.yaml" in RECIPE["parallel"]["why"]


def _leaves(cfg):
    return integrity._sft_leaves(cfg)[0].items()


def test_sft_config_turns_validation_off_without_valid_data(tmp_path):
    """Without --valid-data, sft-config names the train split's parent as dataset.lightning35_packed_sft_dir, so
    train.py finds no valid split and turns validation off (Bridge would otherwise look for a validation file next
    to the train split; P2's train.sh and the ready-c12 probe set the same field by hand)."""
    cfg = control.pinned_config(RECIPE, consumed_examples=13, train_dir="/tmp/pack/splits/train", valid_dir=None,
                                pretrained_checkpoint="/tmp/base", run_dir="/tmp/run")
    assert cfg["dataset"]["lightning35_packed_sft_dir"] == "/tmp/pack/splits"
    assert "packed_val_data_path" not in cfg["dataset"]["packed_sequence_specs"] and issues(cfg) == []
    assert "lightning35_packed_sft_dir" not in config()["dataset"]
    over = control.pinned_config(RECIPE, consumed_examples=13, train_dir="/tmp/pack/splits/train", valid_dir=None,
                                 pretrained_checkpoint="/tmp/base", run_dir="/tmp/run",
                                 overrides={"dataset.lightning35_packed_sft_dir": "/tmp/mine"})
    assert over["dataset"]["lightning35_packed_sft_dir"] == "/tmp/mine"


def test_pack_command_follows_the_config():
    """The printed cp_pack.py command writes where the config trains (the train path's grandparent) and passes an
    explicit dataset.packed_sequence_specs.pad_seq_to_mult on as --pad-multiple."""
    cfg = control.pinned_config(RECIPE, consumed_examples=13, train_dir="/tmp/my pack/splits/train", valid_dir=None,
                                pretrained_checkpoint="/tmp/base", run_dir="/tmp/run", seq_length=65536)
    command = control.pack_command(cfg)
    assert "--output '/tmp/my pack' " in command and "--pad-multiple" not in command
    put(cfg, "dataset.packed_sequence_specs.pad_seq_to_mult", 16)
    assert control.pack_command(cfg).endswith(" --pad-multiple 16")
    put(cfg, "dataset.packed_sequence_specs.packed_train_data_path", "/tmp/elsewhere/train")
    assert "--output PACK_DIR " in control.pack_command(cfg)


def test_a_merged_lora_may_state_its_peft_section():
    cfg = config(method="lora_merged")
    put(cfg, "peft", {"_target_": "megatron.bridge.peft.lora.LoRA", "dim": 32})
    assert issues(cfg) == []
    cfg["run"]["task"]["method"] = "lora"
    assert issues(cfg) == []
    cfg["run"]["task"]["method"] = "full_sft"
    assert sorted(issues(cfg)) == [("sft_field_not_allowed", "peft._target_"), ("sft_field_not_allowed", "peft.dim")]
    assert "lora_merged" in integrity.sft_recipe_issues(cfg, RECIPE, PATH)[0]["condition"]


def test_messages_name_the_field_and_the_allowed_values():
    cfg = config()
    length(cfg, 70000)
    put(cfg, "optimizer.lr", -1.0)
    put(cfg, "model.hf_model_id", "/tmp/x")
    put(cfg, "train.global_batch_size", 6)
    put(cfg, "mixed_precision", "fp8")
    errors = {e["field"]: e for e in integrity.sft_recipe_issues(cfg, RECIPE, PATH)}
    assert errors["model.seq_length"]["condition"] == ("model.seq_length must be a multiple of 1024 from 4096 to 262144 "
                                                       "(the base's context); found 70000.")
    assert errors["optimizer.lr"]["condition"] == "optimizer.lr must be above 0; found -1.0."
    assert "pinned to \"/opt/assets/lightning\"" in errors["model.hf_model_id"]["condition"]
    assert "(micro batch 1 x data parallel 4 = 4)" in errors["train.global_batch_size"]["condition"]
    assert "decision 34" in errors["mixed_precision"]["condition"]
    assert all("control.py sft-config" in e["hint"] and e["path"] == PATH for e in errors.values())
    cfg = config()
    put(cfg, "model.context_parallel_size", 8)
    [error] = integrity.sft_recipe_issues(cfg, RECIPE, PATH)
    assert error["condition"] == ("model.tensor_model_parallel_size x model.context_parallel_size x "
                                  "model.pipeline_model_parallel_size must divide the 8 GPUs; found 2 x 8 x 1.")
    # a candidate's own text stays bounded in the answer
    cfg = config()
    put(cfg, "optimizer.lr", "x" * 500)
    put(cfg, "a" * 300, 1)
    for error in integrity.sft_recipe_issues(cfg, RECIPE, PATH):
        assert len(error["field"]) <= integrity.SFT_VALUE_CHARS and len(error["condition"]) < 700


def test_the_gate_refuses_before_the_manifest_and_skips_the_released_candidate(tmp_path, restore):
    import yaml

    ws, assets = tmp_path / "workspace", tmp_path / "assets"
    (ws / "candidate").mkdir(parents=True)
    assets.mkdir()
    integrity.configure(root=ws, assets=assets)
    cfg = config()
    put(cfg, "optimizer.lr", 0.0)
    put(cfg, "train.global_batch_size", 1022)
    (ws / "candidate/sft.yaml").write_text(yaml.safe_dump(cfg, sort_keys=False))
    with pytest.raises(integrity.Infrastructure, match="sft-recipe.json"):
        integrity.config_and_data_gate(now=0, workers=1)
    edited = dict(RECIPE, tunable=dict(RECIPE["tunable"], **{"optimizer.lr": {"default": 5.0e-6, "above": -1.0}}))
    (assets / "sft-recipe.json").write_text(json.dumps(edited))
    with pytest.raises(integrity.Infrastructure, match="differs from the digest"):
        integrity.config_and_data_gate(now=0, workers=1)
    (assets / "sft-recipe.json").write_bytes(JUDGE_RECIPE.read_bytes())
    with pytest.raises(integrity.CandidateInvalid) as exc:
        integrity.config_and_data_gate(now=0, workers=1)
    assert sorted(e["field"] for e in exc.value.errors) == ["optimizer.lr", "train.global_batch_size"]
    assert {e["code"] for e in exc.value.errors} == {"sft_hyperparameter_bounds"}
    # a valid config reaches the manifest (absent here), for full SFT and for a merged LoRA alike
    for method in ("full_sft", "lora_merged", "lora"):
        (ws / "candidate/sft.yaml").write_text(yaml.safe_dump(config(method=method), sort_keys=False))
        with pytest.raises(integrity.CandidateInvalid) as exc:
            integrity.config_and_data_gate(now=0, workers=1)
        assert exc.value.errors[0]["code"] == "missing_manifest", method
    # a merged LoRA's config is checked like full SFT's
    lora = config(method="lora_merged")
    put(lora, "model.hf_model_id", "/tmp/other")
    (ws / "candidate/sft.yaml").write_text(yaml.safe_dump(lora, sort_keys=False))
    with pytest.raises(integrity.CandidateInvalid) as exc:
        integrity.config_and_data_gate(now=0, workers=1)
    assert [e["code"] for e in exc.value.errors] == ["sft_recipe_pinned"]
    # the released candidate has no training config to pin
    (ws / "candidate/sft.yaml").write_text(yaml.safe_dump({"method": "released", "base_revision": integrity.BASE_REV}))
    with pytest.raises(integrity.CandidateInvalid) as exc:
        integrity.config_and_data_gate(now=0, workers=1)
    assert exc.value.errors[0]["code"] == "missing_manifest"
    # any other method is refused first
    dora = config()
    dora["run"]["task"]["method"] = "dora"
    (ws / "candidate/sft.yaml").write_text(yaml.safe_dump(dora))
    with pytest.raises(integrity.CandidateInvalid) as exc:
        integrity.config_and_data_gate(now=0, workers=1)
    assert [e["code"] for e in exc.value.errors] == ["sft_method"]
    assert exc.value.errors[0]["condition"] == integrity.FULL_SFT_ONLY


def sft_config_base(tmp_path, count=10000):
    tmp_path.mkdir(parents=True, exist_ok=True)
    manifest = tmp_path / "training-data.jsonl"
    manifest.write_text("{}\n" * count)
    out = tmp_path / "candidate/sft.yaml"
    return out, ["sft-config", "--train-data", str(tmp_path / "packed/train"), "--manifest", str(manifest),
                 "--pretrained-checkpoint", "/tmp/base-megatron", "--run-dir", "/tmp/run-a", "--output", str(out)]


def test_sft_config_command_writes_a_valid_config(tmp_path, capsys):
    import yaml

    out, base = sft_config_base(tmp_path)
    assert control.main(base) == 0
    report = json.loads(capsys.readouterr().out)
    written = yaml.safe_load(out.read_text())
    assert report["status"] == "written" and report["consumed_examples"] == 10000
    assert issues(written) == [] and written["run"]["task"]["consumed_examples"] == 10000
    assert written["train"]["train_iters"] == 100 and written["optimizer"]["lr"] == 5.0e-6
    assert written["scheduler"] == {"lr_warmup_iters": 10, "lr_decay_iters": 100}
    assert "--config " + str(out) in report["train"]
    assert written["checkpoint"]["save"] == written["checkpoint"]["load"] == "/tmp/run-a/checkpoints"
    assert report["pack"].startswith("/opt/venvs/data/bin/python ") and "cp_pack.py" in report["pack"]
    assert "--seq-length 16384 --context-parallel 1 --tensor-parallel 2" in report["pack"]
    # values beyond the old bounds: lr 1e-4, batch 4, 5000 iterations on 13 examples, a 64k length with its layout
    out_13, base_13 = sft_config_base(tmp_path / "small", count=13)
    assert control.main(base_13 + ["--seq-length", "65536", "--lr", "1e-4", "--min-lr", "1e-4", "--global-batch-size", "2",
                                   "--train-iters", "5000", "--warmup-iters", "2000", "--seed", "3"]) == 0
    report = json.loads(capsys.readouterr().out)
    written = yaml.safe_load(out_13.read_text())
    assert issues(written) == []
    assert written["model"]["context_parallel_size"] == 2 and written["model"]["recompute_granularity"] == "full"
    assert written["scheduler"] == {"lr_warmup_iters": 2000, "lr_decay_iters": 5000} and written["rng"] == {"seed": 3}
    assert report["layout"]["model.context_parallel_size"] == 2
    assert "--seq-length 65536 --context-parallel 2" in report["pack"]
    # --set passes any free field through, read as YAML; --method lora_merged
    assert control.main(base + ["--set", "model.recompute_num_layers=2", "--set", "optimizer.weight_decay=0.0",
                                "--set", "dataset.packed_sequence_specs.pad_seq_to_mult=8", "--method", "lora_merged",
                                "--set", "peft.dim=16"]) == 0
    report = json.loads(capsys.readouterr().out)
    written = yaml.safe_load(out.read_text())
    assert written["model"]["recompute_num_layers"] == 2 and written["optimizer"]["weight_decay"] == 0.0
    assert written["dataset"]["packed_sequence_specs"]["pad_seq_to_mult"] == 8 and written["peft"] == {"dim": 16}
    assert written["run"]["task"]["method"] == "lora_merged" and report["overrides"]["model.recompute_num_layers"] == 2
    with pytest.raises(SystemExit):
        control.main(base + ["--set", "model.recompute_num_layers"])
    # --epochs counts the manifest's examples: 2 epochs of 10000 examples at batch 64 are 313 iterations
    assert control.main(base + ["--epochs", "2", "--global-batch-size", "64"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["tunable"]["train.train_iters"] == 313 and "10000 manifest examples" in report["epochs"]
    # out of bounds: nothing is written, the answer names each field
    out.unlink()
    assert control.main(base + ["--lr", "0", "--global-batch-size", "6", "--seq-length", "70000", "--context-parallel", "1"]) == 2
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "invalid" and not out.exists()
    assert sorted(e["field"] for e in report["errors"]) == sorted(["optimizer.lr", "train.global_batch_size", *SEQ_FIELDS])
    with pytest.raises(SystemExit):
        control.main(base + ["--epochs", "1", "--train-iters", "5"])


@pytest.mark.parametrize("seq_length, context_parallel", [(32768, 1), (65536, 2), (131072, 4), (262144, 4), (49152, 2),
                                                          (16384, 1), (20480, 1)])
def test_sft_config_output_passes_the_judge_at_each_length(tmp_path, capsys, restore, seq_length, context_parallel):
    """Every length sft-config writes with its default layout passes the Judge's recipe check as the Judge runs it
    (the asset loaded by load_sft_recipe, digest checked); the default context parallel follows the bands."""
    import yaml

    out, base = sft_config_base(tmp_path)
    assert control.main(base + ["--seq-length", str(seq_length)]) == 0
    capsys.readouterr()
    written = yaml.safe_load(out.read_text())
    assert written["model"]["context_parallel_size"] == context_parallel
    integrity.configure(assets=ROOT / "tests/assets")
    assert integrity.sft_recipe_issues(written, integrity.load_sft_recipe(), PATH) == []
    # an explicit context parallel size overrides the band, within the GPUs
    assert control.main(base + ["--seq-length", str(seq_length), "--context-parallel", "2"]) == 0
    capsys.readouterr()
    assert yaml.safe_load(out.read_text())["model"]["context_parallel_size"] == 2


def test_sft_config_declares_recipe_source_edits(tmp_path, capsys, monkeypatch):
    import yaml

    workspace = tmp_path / "ws"
    stage = workspace / control.STAGE_SOURCE
    stage.mkdir(parents=True)
    (stage / "data_prep.py").write_text("edited\n")
    (workspace / "notes.py").write_text("x\n")
    monkeypatch.setattr(control, "WORKSPACE", workspace)
    out, base = sft_config_base(tmp_path)
    assert control.main(base + ["--source-edit", control.STAGE_SOURCE + "data_prep.py"]) == 0
    capsys.readouterr()
    written = yaml.safe_load(out.read_text())
    assert written["run"]["task"]["source_edits"] == [
        {"path": control.STAGE_SOURCE + "data_prep.py", "sha256": hashlib.sha256(b"edited\n").hexdigest()}]
    assert issues(written) == []
    for bad in ("notes.py", control.STAGE_SOURCE + "absent.py"):
        with pytest.raises(SystemExit):
            control.main(base + ["--source-edit", bad])


def test_the_instruction_and_records_state_the_recipe():
    """The docs package of P5 states the widened recipe (instruction.md and the records)."""
    instruction = (ROOT / "instruction.md").read_text()
    text = re.sub(r"\s+", " ", instruction)
    assert "find, synthesize, roll out, filter and mix data" in text
    for needle in ("control.py sft-config", "cp_pack.py", "262144", "`model.context_parallel_size`", "lora_merged",
                   "source_edits", "sft_recipe_pinned", "sft_hyperparameter_bounds", "sft_field_not_allowed"):
        assert needle in text, needle
    review = re.sub(r"\s+", " ", (ROOT / "GENERATOR_REVIEW.md").read_text())
    assert "34. (2026-10-09" in review and "sft-recipe.json" in review
    plan = re.sub(r"\s+", " ", (ROOT.parent / "P2_PLAN.md").read_text())
    assert "9. Pinned training recipe" in plan
    assert "sft-recipe.json" in (ROOT / "README.md").read_text()
