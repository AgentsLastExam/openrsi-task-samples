"""Offline Nemotron 3.5 Lightning full SFT on this image: the recipe, conversion and export finish.

The pinned Megatron-Bridge (0c565c9a) recipes and tools for Nemotron 3.5
Lightning run on this image once five of its facts are taken into account.
The Judge accepts complete models only (P2 plan of 2026-10-08: full SFT, and
since decision 38 a LoRA merged into the base before the export); the
overlay has no PEFT recipe and no adapter export or merge.
This package does that and nothing else; the train venv puts it on the path
(``/opt/task-tools/sft``), so ``import lightning_sft`` works in every process
of ``/opt/venvs/train``.

1. Offline base. The Bridge recipes build their model provider from the
   Nemotron 3 Nano config on the Hugging Face Hub, which Work cannot reach.
   ``lightning_sft.recipes`` builds the same provider from the released base's
   own config at ``/opt/assets/lightning``: both configs describe the same
   architecture (52 layers, hidden 2688, 128 experts, the same layer pattern),
   the Lightning config adds the MTP block that the recipe sets anyway.
2. No APEX. Bridge turns gradient accumulation fusion on whenever Transformer
   Engine imports, but the hybrid model's output layer is a plain Megatron
   ColumnParallelLinear, which then needs APEX's ``fused_weight_gradient_mlp_cuda``
   (the image has no APEX): the model build raises. ``fix_provider`` turns the
   fusion off unless that module is importable; the recipe and
   ``convert-lightning`` apply it. A script of your own that builds a
   provider with ``AutoBridge`` calls ``fix_provider(provider)`` (or
   ``patch_auto_bridge()`` once) before building the model.
3. MTP. The released recipes train the multi token prediction (MTP) block
   with packed data (Megatron rolls the MTP labels within each packed
   sequence). The image's Bridge carries upstream commit 90a98fc3 (build.py
   ``BRIDGE_MTP_LOSS_MASK``), so the MTP loss uses the data's loss mask as
   the main loss does; at the pin it trained every packed token.
   ``recipes.sft_config(mtp=False)`` trains without it; a YAML
   ``null`` for ``model.mtp_num_layers`` alone does not, because the
   recipe's MTP layer pattern still adds the block. A full candidate holds
   every released tensor, the MTP block's included; ``finish_export``
   copies the released MTP tensors into an export that lacks exactly them.
4. Run output. Bridge's recipes put their TensorBoard logs and default
   checkpoint directories (``save`` and ``load``) under
   ``<working directory>/nemo_experiments/default``, so a run started from
   ``/workspace/nemotron`` (as ``control.py`` starts the stage's
   ``train.py``) wrote them into the recipe source, which stays as built
   (and ``/workspace`` goes into every round's snapshot). The overlay's
   recipes move that root to ``RUN_DIR`` (``/tmp/nemo_experiments/default``,
   or the recipe argument ``run_dir``); ``logger.tensorboard_dir``,
   ``checkpoint.save`` and ``checkpoint.load`` in your config still win.
5. Export config. The Bridge export writes a ``config.json`` synthesized
   from the training run (``max_position_embeddings`` equal to the training
   length, among others), which the Judge's serving refuses, and leaves
   its shards at mode 0600. ``lightning_sft.finish_export`` finishes a full
   export as a candidate: the base's ``config.json`` after a check that the
   tensors are the base's, and files readable by all (``convert-lightning
   export`` runs it).
"""
from __future__ import annotations

import importlib
import importlib.util
import os

BASE = "/opt/assets/lightning"
# The run output root of fact 4, and the one of Bridge's recipes (relative to
# the working directory when the recipe runs).
RUN_DIR = "/tmp/nemo_experiments/default"
UPSTREAM_RUN_DIR = os.path.join("nemo_experiments", "default")
# Config sections whose paths the recipes default under the run output root.
RUN_OUTPUT_SECTIONS = ("logger", "checkpoint")
# The APEX extension that Megatron's non Transformer Engine linear layers need
# for gradient accumulation fusion (megatron.core.tensor_parallel.layers).
APEX_WGRAD_MODULE = "fused_weight_gradient_mlp_cuda"
# Provider fields that decide whether a hybrid model has the MTP block (the
# Bridge's HybridModelProvider.finalize appends the MTP layer pattern).
MTP_FIELDS = ("mtp_num_layers", "mtp_hybrid_override_pattern", "mtp_use_repeated_layer", "keep_mtp_spec_in_bf16")


def apex_wgrad_fusion_available() -> bool:
    """Whether APEX's gradient accumulation fusion extension can be imported."""
    try:
        return importlib.util.find_spec(APEX_WGRAD_MODULE) is not None
    except (ImportError, ValueError):
        return False


def fix_provider(provider):
    """Turn gradient accumulation fusion off when APEX is missing (see the
    module docstring); returns the provider."""
    if not apex_wgrad_fusion_available():
        provider.gradient_accumulation_fusion = False
    return provider


def disable_mtp(provider):
    """Remove the MTP block: no MTP layer pattern, no depth, the flags a
    provider built from a config without MTP has."""
    provider.mtp_num_layers = None
    provider.mtp_hybrid_override_pattern = None
    provider.mtp_use_repeated_layer = False
    provider.keep_mtp_spec_in_bf16 = False
    return provider


def has_mtp(settings) -> bool:
    """Whether provider fields (a mapping of ``MTP_FIELDS``) give a model with
    the MTP block, by the rule of HybridModelProvider.finalize: a layer
    pattern, and a positive depth or the repeated layer."""
    if not settings.get("mtp_hybrid_override_pattern"):
        return False
    return bool(settings.get("mtp_use_repeated_layer")) or (settings.get("mtp_num_layers") or 0) > 0


def patch_auto_bridge(adjust=None) -> None:
    """Make every provider that ``AutoBridge.to_megatron_provider`` returns in
    this process go through ``fix_provider`` (and ``adjust``, if given).
    Used by the conversion worker, whose upstream code builds its providers
    itself."""
    from megatron.bridge import AutoBridge

    original = getattr(AutoBridge.to_megatron_provider, "__wrapped__", AutoBridge.to_megatron_provider)

    def to_megatron_provider(self, *args, **kwargs):
        provider = fix_provider(original(self, *args, **kwargs))
        return adjust(provider) if adjust is not None else provider

    to_megatron_provider.__wrapped__ = original
    to_megatron_provider.__doc__ = original.__doc__
    AutoBridge.to_megatron_provider = to_megatron_provider


def move_run_output(cfg, run_dir: str = RUN_DIR, cwd: str | None = None):
    """Fact 4: every path of the config's logger and checkpoint sections
    that a recipe put under ``<cwd>/nemo_experiments/default`` moves to the
    same place under ``run_dir``; returns the config."""
    upstream = os.path.join(cwd or os.getcwd(), UPSTREAM_RUN_DIR)
    run_dir = str(run_dir).rstrip("/")
    for name in RUN_OUTPUT_SECTIONS:
        section = getattr(cfg, name, None)
        for key, value in list(vars(section).items()) if section is not None else ():
            if isinstance(value, str) and (value == upstream or value.startswith(upstream + os.sep)):
                setattr(section, key, run_dir + value[len(upstream):])
    return cfg
