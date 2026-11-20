"""Finish the Hugging Face export of a full Lightning checkpoint as a candidate model.

    /opt/venvs/train/bin/python -m lightning_sft.finish_export --hf-path /workspace/candidate/model

``convert-lightning export`` runs this after the Bridge export; run it
yourself on a full model you export another way. It does these things, in
this order:

0. An export that lacks exactly the base's MTP tensors (every ``mtp.*``
   name, and nothing else differs: an RL trunk Miles saved with the MTP
   head kept off, or a full SFT trained with ``mtp: false``) gets the
   released ones: their bytes, copied from the base's shards into one new
   shard ``model-mtp.safetensors``, and their names in the index. Any other
   difference, some MTP tensors present among them, copies nothing.
1. It checks that the exported tensors (names, shapes and dtypes, from the
   safetensors headers) are exactly the base's, and that
   ``model.safetensors.index.json`` lists every tensor in the shard that
   holds it.
2. Only then it writes the base's ``config.json`` byte for byte. The pinned
   Bridge export (its CPU and GPU backends) writes a config synthesized from
   the training run's own Megatron config (``AutoBridge.from_auto_config``
   on the checkpoint's ``run_config.yaml``): ``max_position_embeddings``
   becomes the training sequence length, ``num_nextn_predict_layers`` the
   recipe's MTP depth (2: one MTP layer applied twice, whose tensors are the
   base's single MTP layer), ``initializer_range`` the recipe's init std,
   and the train venv's transformers 5.12.1 writes it without
   ``num_hidden_layers`` and with ``time_step_limit`` (INFERRED: Bridge
   drops the config class's read only properties). vLLM takes the context
   limit from ``max_position_embeddings``, so the Judge's ``--max-model-len
   262144`` refused such a model. With the tensor set equal to the base's,
   the base's config describes the exported weights exactly.
3. It copies the base's identity files (generation config, chat template,
   tokenizer files) and notices unchanged and removes tokenizer, chat
   template or generation config files the base does not ship: the Judge
   requires them byte for byte, and the pinned Bridge export writes a
   tokenizer_config.json of its own (392 bytes, not the base's 177209) and
   no special_tokens_map.json or notices (readiness B2 export listing, C3).
4. It makes every file and directory of the model readable by all (the
   exporter wrote its shards with mode 0600).

When the tensors differ in any other way it writes nothing and exits 1
(``convert-lightning`` then fails): a full candidate holds exactly the
released tensors. Standard library only, so the data venv (``control.py``,
``validate-candidate``) uses it too.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import stat
import struct
import sys
from pathlib import Path

BASE = "/opt/assets/lightning"
CONFIG = "config.json"
INDEX = "model.safetensors.index.json"
ADAPTER_CONFIG = "adapter_config.json"
# The released MTP block (270 tensors of the base, all in its last shard) and
# the shard step 0 writes them to.
MTP_PREFIX = "mtp."
MTP_SHARD = "model-mtp.safetensors"
COPY_CHUNK = 16 * 1024 * 1024
# A safetensors header larger than this is not one an exporter wrote.
HEADER_LIMIT = 100 * 1024 * 1024
SHOWN = 5  # tensor names quoted per kind of difference
# The files every candidate carries byte for byte (tests/integrity.py
# IDENTITY_FILES and NOTICE_FILES; the base's other *.md files are kept too),
# and the names the Judge refuses unless the base ships them (TOKENIZER_LIKE).
IDENTITY = ("generation_config.json", "chat_template.jinja", "tokenizer.json", "tokenizer_config.json",
            "special_tokens_map.json", "LICENSE", "NOTICE")
TOKENIZER_LIKE = re.compile(r"(?i)^(?:tokenizer.*|.*\.tiktoken|vocab.*|merges\.txt|added_tokens\.json|"
                            r"special_tokens_map.*|chat_template.*|generation_config.*|preprocessor_config\.json|"
                            r"processor_config\.json|.*\.model)$")


class ExportMismatch(RuntimeError):
    """The exported model is not the base's tensor set (or not a full model)."""


def tensor_table(directory) -> dict:
    """``{name: (dtype, shape, shard name)}`` of every ``*.safetensors``
    file in ``directory``, from the headers alone."""
    table = {}
    for shard in sorted(Path(directory).glob("*.safetensors")):
        with shard.open("rb") as stream:
            prefix = stream.read(8)
            if len(prefix) != 8:
                raise ExportMismatch(f"{shard.name}: truncated safetensors file")
            (size,) = struct.unpack("<Q", prefix)
            if not 2 <= size <= HEADER_LIMIT:
                raise ExportMismatch(f"{shard.name}: a safetensors header of {size} bytes")
            try:
                header = json.loads(stream.read(size))
            except (ValueError, UnicodeError) as error:
                raise ExportMismatch(f"{shard.name}: unreadable safetensors header ({error})") from None
        if not isinstance(header, dict):
            raise ExportMismatch(f"{shard.name}: the safetensors header is not an object")
        for name, value in header.items():
            if name == "__metadata__":
                continue
            if not isinstance(value, dict) or not isinstance(value.get("shape"), list):
                raise ExportMismatch(f"{shard.name}: tensor {name} has no shape")
            if name in table:
                raise ExportMismatch(f"tensor {name} occurs in {table[name][2]} and {shard.name}")
            table[name] = (value.get("dtype"), tuple(value["shape"]), shard.name)
    return table


def _names(names) -> str:
    names = sorted(names)
    return ", ".join(names[:SHOWN]) + (", ..." if len(names) > SHOWN else "")


def differences(model: dict, base: dict) -> list:
    """What keeps the tensors of ``model`` from being those of ``base``
    (tables of ``tensor_table``): missing, extra and changed names."""
    missing = base.keys() - model.keys()
    extra = model.keys() - base.keys()
    changed = {n for n in model.keys() & base.keys() if model[n][:2] != base[n][:2]}
    problems = []
    for label, names in (("missing", missing), ("not in the base", extra), ("with another dtype or shape", changed)):
        if names:
            problems.append(f"{len(names)} tensors {label}: {_names(names)}")
    return problems


def index_problems(directory, table: dict) -> list:
    """The index must list exactly the shards' tensors, each in its own shard."""
    path = Path(directory) / INDEX
    if not path.is_file() or path.is_symlink():
        return [f"{INDEX} is missing"]
    try:
        weights = json.loads(path.read_text()).get("weight_map")
    except (ValueError, UnicodeError, AttributeError):
        weights = None
    if not isinstance(weights, dict) or set(weights) != set(table):
        return [f"{INDEX} does not list exactly the tensors of the shards"]
    wrong = {n for n, (_, _, shard) in table.items() if weights[n] != shard}
    return [f"{INDEX} names another shard for {len(wrong)} tensors: {_names(wrong)}"] if wrong else []


def check(model_dir, base=BASE) -> dict:
    """Raise ``ExportMismatch`` unless ``model_dir`` is a full model with
    exactly the base's tensors and a consistent index; returns counts."""
    model_dir, base = Path(model_dir), Path(base)
    if (model_dir / ADAPTER_CONFIG).is_file():
        raise ExportMismatch(f"{model_dir} is a LoRA adapter, not a full model (the Judge accepts complete models "
                             "only: merge the LoRA into the base first)")
    if not (base / CONFIG).is_file():
        raise ExportMismatch(f"{base} has no {CONFIG}: name the released base directory ({BASE})")
    own = tensor_table(model_dir)
    if not own:
        raise ExportMismatch(f"{model_dir} holds no safetensors shards")
    problems = differences(own, tensor_table(base)) + index_problems(model_dir, own)
    if problems:
        raise ExportMismatch("the exported tensors are not the base's: " + "; ".join(problems))
    return {"tensors": len(own), "shards": len({shard for _, _, shard in own.values()})}


def missing_mtp(model: dict, base: dict) -> list:
    """The base's ``mtp.*`` names (sorted) when ``model`` lacks exactly them
    and its other tensors are the base's (tables of ``tensor_table``);
    otherwise an empty list."""
    mtp = {name for name in base if name.startswith(MTP_PREFIX)}
    if not mtp or model.keys() != base.keys() - mtp:
        return []
    if any(model[name][:2] != base[name][:2] for name in model):
        return []
    return sorted(mtp)


def _shard_header(path: Path) -> tuple:
    """``(start of the data, header)`` of a safetensors file."""
    with path.open("rb") as stream:
        (size,) = struct.unpack("<Q", stream.read(8))
        return 8 + size, json.loads(stream.read(size))


def _copy_bytes(source, target, length: int) -> None:
    while length:
        chunk = source.read(min(length, COPY_CHUNK))
        if not chunk:
            raise ExportMismatch(f"{getattr(source, 'name', 'a base shard')}: truncated tensor data")
        target.write(chunk)
        length -= len(chunk)


def _replace_file(path: Path, data: bytes) -> None:
    part = path.with_name(path.name + ".part")
    part.write_bytes(data)
    os.replace(part, path)


def add_released_mtp(model_dir, base=BASE) -> dict:
    """Step 0: copy the released MTP tensors into an export that lacks
    exactly them (``missing_mtp``) and has an index that lists its own
    tensors exactly; anything else is left to ``check``. The new shard holds
    the base's bytes of each tensor, packed in name order with no gap, and
    the index gains their names (and their bytes in ``metadata.total_size``
    when it has one). Returns how many tensors were copied."""
    model_dir, base = Path(model_dir), Path(base)
    if (model_dir / ADAPTER_CONFIG).is_file() or not (base / CONFIG).is_file():
        return {"mtp_copied": 0}
    own, released = tensor_table(model_dir), tensor_table(base)
    names = missing_mtp(own, released) if own else []
    if not names or index_problems(model_dir, own):
        return {"mtp_copied": 0}
    target = model_dir / MTP_SHARD
    if target.exists() or target.is_symlink():
        raise ExportMismatch(f"{MTP_SHARD} is in the export but holds none of the base's MTP tensors")
    sources, header, offset = [], {}, 0
    for shard in sorted({released[name][2] for name in names}):
        start, descriptors = _shard_header(base / shard)
        for name in names:
            if released[name][2] == shard:
                begin, end = descriptors[name]["data_offsets"]
                sources.append((name, base / shard, start + begin, end - begin))
    for name, _, _, length in sorted(sources):
        dtype, shape, _ = released[name]
        header[name] = {"dtype": dtype, "shape": list(shape), "data_offsets": [offset, offset + length]}
        offset += length
    header["__metadata__"] = {"format": "pt"}
    raw = json.dumps(header, separators=(",", ":")).encode()
    raw += b" " * (-len(raw) % 8)
    part = target.with_name(target.name + ".part")
    with part.open("wb") as out:
        out.write(struct.pack("<Q", len(raw)) + raw)
        for _, path, start, length in sorted(sources):
            with path.open("rb") as stream:
                stream.seek(start)
                _copy_bytes(stream, out, length)
    os.replace(part, target)
    index_path = model_dir / INDEX
    index = json.loads(index_path.read_text())
    index["weight_map"].update({name: MTP_SHARD for name in names})
    metadata = index.get("metadata")
    if isinstance(metadata, dict) and type(metadata.get("total_size")) is int:
        metadata["total_size"] += offset
    _replace_file(index_path, (json.dumps(index, indent=2) + "\n").encode())
    return {"mtp_copied": len(names), "mtp_shard": MTP_SHARD, "mtp_bytes": offset}


def make_readable(root) -> None:
    """Add read permission for everyone to every file (and read and search
    permission to every directory) below ``root``; links are left alone."""
    root = Path(root)
    for path in [root, *root.rglob("*")]:
        if path.is_symlink():
            continue
        mode = stat.S_IMODE(path.stat().st_mode)
        wanted = mode | (0o555 if path.is_dir() else 0o444)
        if wanted != mode:
            os.chmod(path, wanted)


def copy_identity(model_dir, base=BASE) -> dict:
    """Copy the base's identity files and notices (and its other ``*.md``)
    unchanged into ``model_dir`` and remove tokenizer, chat template or
    generation config files that the base does not ship; ``config.json`` is
    left to ``write_base_config``. Returns the names copied and removed."""
    model_dir, base = Path(model_dir), Path(base)
    base_names = {p.name for p in base.iterdir() if p.is_file()}
    removed = []
    for path in sorted(model_dir.iterdir()):
        if (path.is_file() or path.is_symlink()) and TOKENIZER_LIKE.match(path.name) and path.name not in base_names:
            path.unlink()
            removed.append(path.name)
    copied = []
    for path in sorted(base.iterdir()):
        if not path.is_file() or not (path.name in IDENTITY or path.suffix == ".md"):
            continue
        target = model_dir / path.name
        if target.is_file() and not target.is_symlink() and target.read_bytes() == path.read_bytes():
            continue
        if target.exists() or target.is_symlink():
            target.unlink()  # a copy of a read only base file, or the exporter's own
        shutil.copyfile(path, target)
        copied.append(path.name)
    return {"identity_copied": copied, "identity_removed": removed}


def write_base_config(model_dir, base=BASE) -> bool:
    """Replace ``config.json`` with the base's bytes; True if it differed."""
    source, target = Path(base) / CONFIG, Path(model_dir) / CONFIG
    data = source.read_bytes()
    differed = not target.is_file() or target.is_symlink() or target.read_bytes() != data
    if target.exists() or target.is_symlink():
        target.unlink()
    target.write_bytes(data)
    return differed


def finish(model_dir, base=BASE) -> dict:
    """The released MTP tensors into an export that lacks only them, then
    ``check``, the base's ``config.json``, identity files and notices, and
    readable files."""
    copied = add_released_mtp(model_dir, base)
    report = check(model_dir, base)
    report.update(copied)
    report["config_replaced"] = write_base_config(model_dir, base)
    report.update(copy_identity(model_dir, base))
    make_readable(model_dir)
    report.update(config="the base's, byte for byte", model=str(model_dir))
    return report


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--hf-path", type=Path, required=True, help="The exported full model directory.")
    parser.add_argument("--base", type=Path, default=Path(BASE), help="The released base directory.")
    args = parser.parse_args(argv)
    try:
        report = finish(args.hf_path, args.base)
    except ExportMismatch as error:
        print(json.dumps({"status": "not_finished", "problem": str(error)}), flush=True)
        return 1
    print(json.dumps({"status": "finished", **report}, sort_keys=True), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
