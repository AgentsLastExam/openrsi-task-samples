"""Context parallel aligned, tail aware packing of chat rows for stage1_sft (P5, 2026-10-11).

    /opt/venvs/data/bin/python /opt/task-tools/cp_pack.py --input ROWS.jsonl --output PACK_DIR \
        --seq-length 65536 --context-parallel 2 [--tensor-parallel 2] [--long tail|head|drop]

``control.py sft-config`` prints this command for its config ("pack"); point
its ``--train-data`` at ``PACK_DIR/splits/train``. What it does that
data_prep.py does not:

1. Each row (an OpenAI chat record with ``messages`` and optional ``tools``,
   the rows a data_prep.py blend names) is rendered and tokenized with
   data_prep.py's own functions (``nemotron.data_prep.core``: the lightning35
   chat template, the role based loss mask, one document per sub sequence).
   An assistant message with ``"weight": 0`` (the OpenAI fine tuning field;
   1, the default, trains) stays in the context, rendered as it is, but none
   of its tokens carries the main loss; the chat template never renders the
   field, so the input ids do not change. data_prep.py ignores the field. The
   MTP loss follows the same mask only where the Bridge passes it to the
   model (``lightning_sft`` fact 3); at the Bridge pin it trains every token.
   A row with ``<think>`` or ``</think>`` in an assistant message's content
   (the inline reasoning form) is skipped: data_prep.py's renderer silently
   shifts the loss mask of such a turn by the length of ``<think></think>``
   or fails the row; give the reasoning in ``reasoning_content``. The report
   counts every skip by its reason (``skip_reasons``).
2. A row whose documents all fit is kept whole. A longer row is, with
   ``--long tail`` (the default), cut to its tail: the messages before its
   first assistant message (system prompt and task) plus the longest run of
   whole turns, from an assistant message to the end, that fits, rendered
   again; with ``--long head`` it is cut to its head instead: the messages
   up to the latest assistant message whose whole prefix fits, so every kept
   turn keeps the context it has in the whole row's render (a prefix of it)
   and the end is lost; with ``--long drop``, or when not even its last (``tail``) or first
   (``head``) turn fits, it is dropped. data_prep.py instead keeps the first
   pack size tokens of a long document, which cuts inside a turn. Every
   decision is counted in the report.
3. Each document is padded with the tokenizer's end of turn token
   ``<|im_end|>`` at loss mask 0 so that its training length (length minus 1,
   the labels shift) is a multiple of the topology: the rule of
   ``nemotron.kit.recipe_loader.derive_pad_seq_to_mult`` (2 x CP when
   CP > 1, CP x TP with sequence parallel and TP > 1), with context parallel
   also 2 x CP x TP, the multiple the ready-c12 measurement used (cp_align.py
   padded the data_prep.py packs to 8 at CP 2 and TP 2), and
   ``--pad-multiple``. Its loss mask is then stored as data_prep.py stores it
   (``nemotron.data_prep.packing.materialize``): shifted one to the left for the
   labels, since Megatron-Bridge's packed collate trains label
   ``input_ids[j+1]`` where ``loss_mask[j]`` is set.
4. The padded documents are packed into rows of at most the sequence length
   with data_prep.py's packer (same algorithm and seed) and written as
   data_prep.py writes them: ``PACK_DIR/splits/train/shard_000000.parquet``
   (and ``splits/valid`` with ``--valid-ratio``), columns input_ids,
   loss_mask and seq_start_id, plus ``PACK_DIR/cp_pack_report.json``.

Runs in the data venv (transformers, pyarrow and the nemotron package of
data_prep.py). The core functions below take any renderer, so the rules are
tested without them.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
from pathlib import Path
import random
import sys

TOKENIZER = "/opt/assets/lightning"
PAD_TOKEN = "<|im_end|>"
REPORT = "cp_pack_report.json"


class Skip(Exception):
    """A row data_prep.py would filter too (invalid conversation, template failure, no trainable turn)."""


def pad_multiple(context_parallel=1, tensor_parallel=1, sequence_parallel=True, explicit=None):
    """The training length multiple of a packed document: derive_pad_seq_to_mult of the stage's train.py, and
    with context parallel 2 x CP x TP, as measured (8 at CP 2, TP 2)."""
    cp = 2 * context_parallel if context_parallel > 1 else 1
    sp = context_parallel * tensor_parallel if sequence_parallel and tensor_parallel > 1 else 1
    measured = 2 * context_parallel * tensor_parallel if context_parallel > 1 else 1
    return math.lcm(explicit or 1, cp, sp, measured)


def padded_length(length, multiple):
    """Stored length of a document of length tokens once its training length (length minus 1) is a multiple."""
    return -(-(length - 1) // multiple) * multiple + 1


def fits(docs, seq_length, multiple):
    return all(padded_length(len(ids), multiple) <= seq_length for ids, _ in docs)


def first_assistant(messages):
    return next((i for i, m in enumerate(messages) if isinstance(m, dict) and m.get("role") == "assistant"), None)


def fit_row(messages, tools, render, seq_length, multiple, long="tail"):
    """(decision, documents, kept message count) of one row.

    decision is whole, tail, head or drop. render(messages, tools) gives the
    row's [(input_ids, loss_mask)] or raises Skip. A tail keeps the messages
    before the first assistant message and the longest tail, from an
    assistant message on, whose documents all fit (the most turns that fit);
    a head keeps the longest prefix ending in an assistant message that fits."""
    docs = render(messages, tools)
    if fits(docs, seq_length, multiple):
        return "whole", docs, len(messages)
    first = first_assistant(messages)
    if long not in ("tail", "head") or first is None:
        return "drop", [], 0
    prefix = messages[:first]
    starts = [i for i in range(first + 1, len(messages))
              if isinstance(messages[i], dict) and messages[i].get("role") == "assistant"]

    def attempt(start):
        try:
            cut = render(prefix + messages[start:], tools)
        except Skip:
            return None
        return cut if cut and fits(cut, seq_length, multiple) else None

    if long == "head":
        return fit_head(messages, tools, render, seq_length, multiple, [first] + starts)

    # The tail shrinks as its start moves on, so the earliest start that fits is found by bisection,
    # then confirmed (and searched on forward if a render is not monotone).
    low, high = 0, len(starts)
    while low < high:
        mid = (low + high) // 2
        if attempt(starts[mid]) is not None:
            high = mid
        else:
            low = mid + 1
    for start in starts[low:]:
        cut = attempt(start)
        if cut is not None:
            return "tail", cut, len(prefix) + len(messages) - start
    return "drop", [], 0


def fit_head(messages, tools, render, seq_length, multiple, ends):
    """("head", documents, kept count) of the longest prefix messages[:end + 1], end one of the assistant indexes
    ends, whose documents all fit, else ("drop", [], 0)."""
    def attempt(end):
        try:
            cut = render(messages[:end + 1], tools)
        except Skip:
            return None
        return cut if cut and fits(cut, seq_length, multiple) else None

    # The head grows with its end, so the latest end that fits is found by bisection, then confirmed (and searched
    # on backward if a render is not monotone).
    low, high = 0, len(ends)
    while low < high:
        mid = (low + high) // 2
        if attempt(ends[mid]) is not None:
            low = mid + 1
        else:
            high = mid
    for end in reversed(ends[:low]):
        cut = attempt(end)
        if cut is not None:
            return "head", cut, end + 1
    return "drop", [], 0


def pad_document(ids, mask, multiple, pad_id):
    """The document padded with pad_id at loss mask 0 to its padded length."""
    pad = padded_length(len(ids), multiple) - len(ids)
    return list(ids) + [pad_id] * pad, list(mask) + [0] * pad


def align_loss_mask(mask):
    """The per token mask of a document in Megatron-Bridge label semantics, as data_prep.py stores it
    (nemotron.data_prep.packing.materialize._align_loss_mask_for_labels): GPTSFTPackedDataset.collate_fn takes the
    labels input_ids[start+1:end] and the mask loss_mask[start:end-1] of each document, so loss_mask[j] gates the
    label input_ids[j+1]: aligned[j] = mask[j+1], and the last position, which has no label, 0."""
    return [int(m) for m in mask[1:]] + [0] if mask else []


def first_fit_shuffle(lengths, capacity, seed):
    """Bins of indices: the lengths in a seeded random order, each into the first bin it fits (data_prep.py's default)."""
    order = list(range(len(lengths)))
    random.Random(seed).shuffle(order)
    bins, room = [], []
    for i in order:
        for b, free in enumerate(room):
            if lengths[i] <= free:
                bins[b].append(i)
                room[b] -= lengths[i]
                break
        else:
            bins.append([i])
            room.append(capacity - lengths[i])
    return bins


def pack_bins(lengths, capacity, algorithm, seed):
    """(bins, packer name): data_prep.py's packer when the nemotron package is there, else the same first fit shuffle."""
    try:
        from nemotron.data_prep.packing.algorithms import get_packer  # noqa: PLC0415 (the data venv's)
    except ImportError:
        if algorithm != "first_fit_shuffle":
            raise SystemExit("cp_pack: --algorithm %s needs the nemotron package of the data venv" % algorithm)
        return first_fit_shuffle(lengths, capacity, seed), "cp_pack first_fit_shuffle"
    bins, _ = get_packer(algorithm, capacity, seed=seed).pack(list(lengths))
    return bins, "nemotron.data_prep " + algorithm


def split_of(row_key, valid_ratio, seed):
    """train or valid for a row, from a seeded hash of the row (stable across runs)."""
    if valid_ratio <= 0:
        return "train"
    digest = hashlib.sha256(("%d:" % seed).encode() + row_key).digest()
    return "valid" if int.from_bytes(digest[:8], "big") / 2 ** 64 < valid_ratio else "train"


def flatten_content(messages):
    """The messages with every list content as the string the Judge's vLLM renders: its chat template takes the
    "string" content format, so the text parts of a list are joined by a newline (OpenHands sends user and tool
    contents as lists of text parts). Rendered as is, a list would reach the template as its Python text."""
    out = []
    for m in messages:
        c = m.get("content") if isinstance(m, dict) else None
        if isinstance(c, list):
            m = dict(m, content="\n".join(p if isinstance(p, str) else str(p.get("text") or "") for p in c
                                          if isinstance(p, str) or (isinstance(p, dict) and p.get("type", "text") == "text")))
        out.append(m)
    return out


THINK_TAGS = ("<think>", "</think>")


def inline_think(messages):
    """Whether an assistant message carries its reasoning inline in its content (the form data_prep.py misrenders)."""
    return any(isinstance(m, dict) and m.get("role") == "assistant" and isinstance(m.get("content"), str)
               and any(tag in m["content"] for tag in THINK_TAGS) for m in messages)


def weight_of(message):
    """0 or 1: an assistant message's ``weight`` (default 1); any other value is a Skip."""
    weight = message.get("weight", 1)
    if weight not in (0, 1) or isinstance(weight, bool):
        raise Skip("weight must be 0 or 1")
    return weight


def weighted_chunks(chunks, messages, split):
    """The chunks of one sub sequence with the assistant chunk of every ``weight`` 0 message relabeled so that it
    carries no loss. chat_template.split_template_into_messages gives every assistant message its own chunk, in
    order: all of them, or, when the row has reasoning (split, start_from_last_user), those after the sub
    sequence's last user message (earlier ones are prompt anyway)."""
    last_user = max((i for i, m in enumerate(messages) if m.get("role") == "user"), default=-1) if split else -1
    weights = [weight_of(m) for m in messages[last_user + 1:] if m.get("role") == "assistant"]
    slots = [i for i, chunk in enumerate(chunks) if chunk["role"] == "assistant"]
    if len(slots) != len(weights):
        raise Skip("assistant chunks do not match assistant messages")
    out = [dict(chunk) for chunk in chunks]
    for i, weight in zip(slots, weights):
        if weight == 0:
            out[i]["role"] = "assistant_weight_0"  # _tokenize_chunks_with_mask trains role "assistant" only
    return out


def pack(rows, render, *, seq_length, multiple, pad_id, long="tail", algorithm="first_fit_shuffle", seed=42,
         valid_ratio=0.0):
    """({split: [(input_ids, loss_mask, seq_start_id)]}, report) of an iterable of (row_key, record)."""
    report = {"seq_length": seq_length, "pad_multiple": multiple, "pad_id": pad_id, "long": long, "rows": 0,
              "whole": 0, "tail": 0, "head": 0, "drop": 0, "skipped": 0, "documents": 0, "documents_without_loss": 0,
              "tokens": 0, "pad_tokens": 0, "loss_tokens": 0, "tail_messages_dropped": 0,
              "head_messages_dropped": 0, "weight_0_messages": 0,
              "skip_reasons": {}, "dropped_rows": []}
    docs = {"train": [], "valid": []}
    for key, record in rows:
        report["rows"] += 1
        messages, tools = record.get("messages"), record.get("tools")
        if not isinstance(messages, list) or not messages:
            report["skipped"] += 1
            report["skip_reasons"]["no messages"] = report["skip_reasons"].get("no messages", 0) + 1
            continue
        messages = flatten_content(messages)
        report["weight_0_messages"] += sum(1 for m in messages if isinstance(m, dict) and m.get("role") == "assistant"
                                           and m.get("weight", 1) == 0)
        try:
            decision, kept, count = fit_row(messages, tools, render, seq_length, multiple, long)
        except Skip as exc:
            report["skipped"] += 1
            report["skip_reasons"][str(exc)] = report["skip_reasons"].get(str(exc), 0) + 1
            continue
        report[decision] += 1
        if decision == "drop":
            if len(report["dropped_rows"]) < 100:
                report["dropped_rows"].append(report["rows"])
            continue
        if decision in ("tail", "head"):
            report[decision + "_messages_dropped"] += len(messages) - count
        split = split_of(key, valid_ratio, seed)
        for ids, mask in kept:
            if not any(mask):
                report["documents_without_loss"] += 1
                continue
            padded_ids, padded_mask = pad_document(ids, mask, multiple, pad_id)
            aligned = align_loss_mask(padded_mask)
            report["documents"] += 1
            report["tokens"] += len(ids)
            report["pad_tokens"] += len(padded_ids) - len(ids)
            report["loss_tokens"] += sum(aligned)
            docs[split].append((padded_ids, aligned))
    out = {}
    for split, items in docs.items():
        if not items:
            continue
        bins, packer = pack_bins([len(ids) for ids, _ in items], seq_length, algorithm, seed)
        packed = []
        for members in bins:
            input_ids, loss_mask, starts = [], [], []
            for i in members:
                starts.append(len(input_ids))
                input_ids.extend(items[i][0])
                loss_mask.extend(items[i][1])
            assert len(input_ids) <= seq_length
            packed.append((input_ids, loss_mask, starts))
        out[split] = packed
        report["packer"] = packer
        report["packed_rows_" + split] = len(packed)
    return out, report


def write_parquet(path, packed):
    """One shard as data_prep.py's ParquetShardWriter writes it (input_ids int32, loss_mask uint8, seq_start_id int32 lists)."""
    import pyarrow as pa  # noqa: PLC0415 (the data venv's)
    import pyarrow.parquet as pq  # noqa: PLC0415

    schema = pa.schema([("input_ids", pa.list_(pa.int32())), ("loss_mask", pa.list_(pa.uint8())),
                        ("seq_start_id", pa.list_(pa.int32()))])
    table = pa.Table.from_arrays([pa.array([r[0] for r in packed], type=pa.list_(pa.int32())),
                                  pa.array([r[1] for r in packed], type=pa.list_(pa.uint8())),
                                  pa.array([r[2] for r in packed], type=pa.list_(pa.int32()))], schema=schema)
    path.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(table, str(path), compression="zstd", row_group_size=1000)


def nemotron_renderer(tokenizer_path, chat_template="lightning35"):
    """(render, pad_id) with data_prep.py's own rendering, masking and tokenization (nemotron.data_prep.core)."""
    from transformers import AutoTokenizer  # noqa: PLC0415 (the data venv's)
    from nemotron.data_prep.core import chat_sft_shard_core as core  # noqa: PLC0415
    from nemotron.data_prep.core.chat_template import (  # noqa: PLC0415
        create_masked_messages, replace_json_args, split_system_user_chunks, validate_conversation)

    tokenizer = AutoTokenizer.from_pretrained(tokenizer_path)
    core._apply_chat_template(tokenizer, chat_template)
    pad_id = tokenizer.convert_tokens_to_ids(PAD_TOKEN)
    if not isinstance(pad_id, int) or pad_id < 0 or pad_id == tokenizer.unk_token_id:
        raise SystemExit("cp_pack: the tokenizer at %s has no %s token; give --pad-id" % (tokenizer_path, PAD_TOKEN))

    def render(messages, tools):
        valid, _ = validate_conversation(messages, tools)
        if not valid:
            raise Skip("invalid conversation")
        if inline_think(messages):
            raise Skip("inline think tags in assistant content")
        try:
            masked = create_masked_messages(replace_json_args(messages), tokenizer, tools)
        except Exception as exc:  # data_prep.py drops such a row too
            raise Skip(type(exc).__name__) from None
        split = any(m.get("reasoning_content") for m in messages)  # create_masked_messages' has_thinking
        docs = []
        for chunks, sub in masked:
            chunks = weighted_chunks(split_system_user_chunks(chunks), sub, split)
            ids, mask = core._tokenize_chunks_with_mask(tokenizer, chunks)
            if ids:
                docs.append((ids, mask))
        if not docs:
            raise Skip("no trainable assistant turn")
        return docs

    return render, pad_id


def read_rows(paths):
    for path in paths:
        with open(path, "rb") as stream:
            for line in stream:
                if line.strip():
                    yield line.strip(), json.loads(line)


def parse(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--input", action="append", required=True, help="a JSONL file of chat rows; repeat for more")
    parser.add_argument("--output", required=True, help="the pack directory (splits/train, splits/valid, the report)")
    parser.add_argument("--seq-length", type=int, required=True, help="the sequence length of sft.yaml")
    parser.add_argument("--context-parallel", type=int, default=1, help="model.context_parallel_size of sft.yaml")
    parser.add_argument("--tensor-parallel", type=int, default=2, help="model.tensor_model_parallel_size of sft.yaml")
    parser.add_argument("--no-sequence-parallel", action="store_true", help="sft.yaml sets model.sequence_parallel false")
    parser.add_argument("--pad-multiple", type=int, default=None, help="a further multiple of each document's training length")
    parser.add_argument("--pad-id", type=int, default=None, help="the pad token id (default: the tokenizer's <|im_end|>)")
    parser.add_argument("--long", choices=("tail", "head", "drop"), default="tail",
                        help="a row longer than the sequence length: cut to the tail turns that fit (default), to the "
                             "head turns that fit, or drop it")
    parser.add_argument("--algorithm", default="first_fit_shuffle", help="data_prep.py's packing algorithm")
    parser.add_argument("--seed", type=int, default=42, help="the packing and split seed (data_prep.py's sample_seed)")
    parser.add_argument("--valid-ratio", type=float, default=0.0, help="share of rows in splits/valid (default none)")
    parser.add_argument("--tokenizer", default=TOKENIZER)
    args = parser.parse_args(argv)
    if args.seq_length < 2 or args.context_parallel < 1 or args.tensor_parallel < 1 or not 0 <= args.valid_ratio < 1:
        parser.error("--seq-length, --context-parallel, --tensor-parallel or --valid-ratio out of range")
    return args


def main(argv=None, renderer=None):
    args = parse(argv)
    output = Path(args.output)
    if output.exists() and any(output.iterdir()):
        raise SystemExit("cp_pack: %s is not empty; give a new directory" % output)
    multiple = pad_multiple(args.context_parallel, args.tensor_parallel, not args.no_sequence_parallel, args.pad_multiple)
    render, pad_id = renderer if renderer is not None else nemotron_renderer(args.tokenizer)
    pad_id = pad_id if args.pad_id is None else args.pad_id
    packed, report = pack(read_rows(args.input), render, seq_length=args.seq_length, multiple=multiple, pad_id=pad_id,
                          long=args.long, algorithm=args.algorithm, seed=args.seed, valid_ratio=args.valid_ratio)
    if "train" not in packed:
        raise SystemExit("cp_pack: no row fits a training split: " + json.dumps({k: report[k] for k in
                                                                                ("rows", "whole", "tail", "head", "drop", "skipped")}))
    output.mkdir(parents=True, exist_ok=True)
    for split, rows in packed.items():
        write_parquet(output / "splits" / split / "shard_000000.parquet", rows)
    report.update(inputs=[str(p) for p in args.input], context_parallel=args.context_parallel,
                  tensor_parallel=args.tensor_parallel, sequence_parallel=not args.no_sequence_parallel,
                  train_data=str(output / "splits" / "train"),
                  valid_data=str(output / "splits" / "valid") if "valid" in packed else None)
    (output / REPORT).write_text(json.dumps(report, indent=1))
    print(json.dumps({k: v for k, v in report.items() if k != "dropped_rows"}, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
