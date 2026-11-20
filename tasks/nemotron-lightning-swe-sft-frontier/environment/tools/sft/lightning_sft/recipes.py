"""The Nemotron 3.5 Lightning full SFT recipe, built offline on this image.

The recipe target for the stage1_sft ``train.py`` config (its ``recipe:``
section; the other keys there are keyword arguments)::

    recipe:
      _target_: lightning_sft.recipes.sft_config     # full SFT
      run_dir: /tmp/runs/my-sft                      # optional: logs and default checkpoints

The Judge accepts complete models only (``run.task.method`` ``full_sft`` or
``lora_merged``, a LoRA merged into the base before the export; it refuses an
adapter directory). There is no PEFT recipe here; sft-recipe.json lets a
``lora_merged`` sft.yaml state a ``peft`` section. A candidate's sft.yaml
follows the recipe of sft-recipe.json (decision 34, widened for P5;
``control.py sft-config`` writes one), which keeps MTP as released: the
Judge refuses ``recipe.mtp: false``, so the ``mtp`` argument serves
measurements only.

It returns the pinned Megatron-Bridge recipe (``nemotron_3_5_lightning_sft_config``)
with these changes only:

* the model provider comes from the released base's config at
  ``/opt/assets/lightning`` instead of the Nemotron 3 Nano config on the Hub
  (the recipe's model ids point at the base while it runs), and the model id,
  revision and tokenizer name the base;
* gradient accumulation fusion is off unless APEX's extension is importable
  (``lightning_sft.fix_provider``);
* with ``mtp=False`` the MTP block is removed (``lightning_sft.disable_mtp``);
* the TensorBoard logs and the default checkpoint directories go under
  ``run_dir`` (default ``/tmp/nemo_experiments/default``) instead of the
  working directory (``lightning_sft.move_run_output``); the config's own
  ``logger.tensorboard_dir``, ``checkpoint.save`` and ``checkpoint.load``
  still win.

MTP (multi token prediction) is on by default, as in the released recipes;
Megatron rolls the MTP labels within each packed sequence, so it trains on
packed data. Turning it off saves the memory and time of the extra full
vocabulary logits. Mind the export: the candidate of a full SFT must hold
every tensor of the released checkpoint, the MTP layers included, so a full
SFT trained without MTP exports without them and fails that check unless the
released MTP tensors are added back.
"""
from __future__ import annotations

import contextlib

from lightning_sft import BASE, RUN_DIR, disable_mtp, fix_provider, move_run_output

RECIPE_MODULE = "megatron.bridge.recipes.nemotronh.h100.nemotron_3_nano"
# The recipe module's Hub ids and revision, read when the recipe runs.
RECIPE_IDS = ("_NEMOTRON_3_NANO_MODEL_ID", "_NEMOTRON_3_5_LIGHTNING_MODEL_ID", "_NEMOTRON_3_5_LIGHTNING_MODEL_REVISION")


def _recipe_module():
    import importlib

    return importlib.import_module(RECIPE_MODULE)


@contextlib.contextmanager
def local_base(module, base: str = BASE):
    """While the recipe runs, its model ids name ``base`` (no revision);
    the module's own values come back afterwards."""
    saved = {name: getattr(module, name) for name in RECIPE_IDS}
    module._NEMOTRON_3_NANO_MODEL_ID = base
    module._NEMOTRON_3_5_LIGHTNING_MODEL_ID = base
    module._NEMOTRON_3_5_LIGHTNING_MODEL_REVISION = None
    try:
        yield module
    finally:
        for name, value in saved.items():
            setattr(module, name, value)


def finish(cfg, *, mtp: bool = True, base: str = BASE, run_dir: str = RUN_DIR):
    """The image changes on a recipe's config (see the module docstring)."""
    cfg.model.hf_model_id = base
    cfg.model.hf_model_revision = None
    cfg.tokenizer.tokenizer_model = base
    cfg.tokenizer.hf_tokenizer_kwargs = {}
    fix_provider(cfg.model)
    if not mtp:
        disable_mtp(cfg.model)
    move_run_output(cfg, run_dir)
    return cfg


def sft_config(mtp: bool = True, base: str = BASE, run_dir: str = RUN_DIR):
    """Full SFT: Bridge's ``nemotron_3_5_lightning_sft_config``, offline."""
    with local_base(_recipe_module(), base) as recipe:
        cfg = recipe.nemotron_3_5_lightning_sft_config()
    return finish(cfg, mtp=mtp, base=base, run_dir=run_dir)
