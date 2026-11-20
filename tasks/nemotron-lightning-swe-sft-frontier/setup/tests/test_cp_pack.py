"""cp_pack.py (P5, 2026-10-11): context parallel aligned, tail aware packing.

The rules run here with a stand in renderer (one token per word of each
message, the loss on assistant messages), so they need neither the
tokenizer nor the nemotron package of the data venv; the Parquet writer runs
when pyarrow is installed.
"""
from __future__ import annotations

import importlib
import json
import shlex
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.dont_write_bytecode = True
for sub in ("tests", "environment/tools", "setup"):
    if str(ROOT / sub) not in sys.path:
        sys.path.insert(0, str(ROOT / sub))

cp_pack = importlib.import_module("cp_pack")
control = importlib.import_module("control")
PAD = 11  # <|im_end|> of the released tokenizer


def render(messages, tools=None):
    """One document: a token per word of each message (its role's id), the loss on assistant messages."""
    roles = {"system": 1, "user": 2, "assistant": 3, "tool": 4}
    ids, mask = [], []
    for message in messages:
        words = message["content"].split()
        ids += [roles[message["role"]]] * len(words)
        mask += [int(message["role"] == "assistant")] * len(words)
    if not any(mask):
        raise cp_pack.Skip("no trainable assistant turn")
    return [(ids, mask)]


def trajectory(turns, words=10, prompt=20):
    """system and user of prompt words each, then turns of (assistant, tool) of words words each."""
    messages = [{"role": "system", "content": "s " * prompt}, {"role": "user", "content": "u " * prompt}]
    for n in range(turns):
        messages += [{"role": "assistant", "content": ("a%d " % n) * words}, {"role": "tool", "content": "t " * words}]
    return messages


def test_pad_multiple_follows_the_topology():
    assert cp_pack.pad_multiple(1, 1, False) == 1
    assert cp_pack.pad_multiple(1, 2, True) == 2  # sequence parallel: CP x TP
    assert cp_pack.pad_multiple(2, 2, True) == 8  # the ready-c12 measurement (cp_align.py, 8)
    assert cp_pack.pad_multiple(4, 2, True) == 16
    assert cp_pack.pad_multiple(2, 1, False) == 4  # 2 x CP
    assert cp_pack.pad_multiple(1, 1, False, explicit=3) == 3
    assert cp_pack.padded_length(9, 8) == 9 and cp_pack.padded_length(10, 8) == 17 and cp_pack.padded_length(1, 8) == 1
    ids, mask = cp_pack.pad_document([5] * 10, [1] * 10, 8, PAD)
    assert ids == [5] * 10 + [PAD] * 7 and mask == [1] * 10 + [0] * 7 and (len(ids) - 1) % 8 == 0


def test_fit_row_keeps_whole_rows_and_cuts_long_ones_to_their_tail():
    messages = trajectory(10)  # 40 prompt tokens + 10 x 20 = 240 tokens
    assert cp_pack.fit_row(messages, None, render, 241, 1)[0] == "whole"
    decision, docs, kept = cp_pack.fit_row(messages, None, render, 100, 1)
    # the prompt (40) and the last three turns (60) fit 100; four would not
    assert decision == "tail" and kept == 2 + 6
    [(ids, mask)] = docs
    assert len(ids) == 100 and ids[:40] == [1] * 20 + [2] * 20 and ids[-10:] == [4] * 10
    assert ids[40:50] == [3] * 10 and sum(mask) == 30
    # never the head: the first turns are what a cut drops
    assert decision != "whole" and render(messages)[0][0][40:50] == [3] * 10
    # the padding counts toward the length
    assert cp_pack.fit_row(messages, None, render, 100, 8)[2] == 2 + 4
    # --long drop, and a row whose last turn alone does not fit
    assert cp_pack.fit_row(messages, None, render, 100, 1, long="drop")[0] == "drop"
    assert cp_pack.fit_row(messages, None, render, 50, 1)[0] == "drop"
    # a tail whose render has nothing to train is not a tail
    no_loss = trajectory(1) + [{"role": "user", "content": "u " * 200}]
    assert cp_pack.fit_row(no_loss, None, render, 100, 1)[0] == "drop"


def test_fit_row_head_keeps_the_earliest_turns_that_fit():
    """--long head: the longest prefix that ends in an assistant message and fits, so every kept turn has the context
    it has in the whole row's render; the end of the trajectory is what the cut drops."""
    messages = trajectory(10)  # 40 prompt tokens + 10 x (assistant 10, tool 10)
    decision, docs, kept = cp_pack.fit_row(messages, None, render, 100, 1, long="head")
    # the prompt (40) and a0, t0, a1, t1, a2 (50) fit 100; ending at a3 would need 110
    assert (decision, kept) == ("head", 7)
    [(ids, mask)] = docs
    assert ids == render(messages)[0][0][:90] and sum(mask) == 30 and ids[-10:] == [3] * 10
    assert cp_pack.fit_row(messages, None, render, 89, 8, long="head")[2] == 5  # the padding counts
    assert cp_pack.fit_row(messages, None, render, 49, 1, long="head")[0] == "drop"  # not even the first turn
    assert cp_pack.fit_row(messages, None, render, 241, 1, long="head")[0] == "whole"
    long_rows = [(b"r%d" % i, {"messages": trajectory(turns)}) for i, turns in enumerate((2, 10))]
    _, report = cp_pack.pack(long_rows, render, seq_length=100, multiple=1, pad_id=PAD, long="head")
    assert (report["whole"], report["head"], report["head_messages_dropped"], report["tail"]) == (1, 1, 22 - 7, 0)
    for seq in (47, 60, 333, 900):
        best = (seq - 47) // 14
        assert cp_pack.fit_row(trajectory(64, words=7), None, render, seq, 1, long="head")[:3:2] == ("head", 3 + 2 * best)


def test_fit_row_bisection_finds_the_most_turns_that_fit():
    messages = trajectory(64, words=7)
    for seq in (60, 100, 333, 500, 900):
        decision, docs, kept = cp_pack.fit_row(messages, None, render, seq, 1)
        best = max(k for k in range(1, 65) if 40 + 14 * k <= seq) if seq >= 54 else 0
        assert (decision, kept) == ("tail", 2 + 2 * best), seq
        assert len(docs[0][0]) == 40 + 14 * best


def test_pack_aligns_documents_and_reports_every_decision():
    rows = [(b"r%d" % i, {"messages": trajectory(turns)}) for i, turns in enumerate((1, 2, 30, 3))]
    rows.append((b"bad", {"messages": [{"role": "user", "content": "only a question"}]}))
    rows.append((b"empty", {"messages": []}))
    packed, report = cp_pack.pack(rows, render, seq_length=256, multiple=8, pad_id=PAD)
    assert set(packed) == {"train"}
    assert {k: report[k] for k in ("rows", "whole", "tail", "drop", "skipped", "documents")} == {
        "rows": 6, "whole": 3, "tail": 1, "drop": 0, "skipped": 2, "documents": 4}
    assert report["skip_reasons"] == {"no trainable assistant turn": 1, "no messages": 1}
    assert report["tail_messages_dropped"] > 0 and report["pad_multiple"] == 8 and report["pad_id"] == PAD
    for input_ids, loss_mask, starts in packed["train"]:
        assert len(input_ids) == len(loss_mask) <= 256 and starts[0] == 0
        bounds = starts + [len(input_ids)]
        for a, b in zip(bounds, bounds[1:]):
            assert (b - a - 1) % 8 == 0  # every document's training length is aligned
            doc_ids, doc_mask = input_ids[a:b], loss_mask[a:b]
            assert all(m == 0 for t, m in zip(doc_ids, doc_mask) if t == PAD) and doc_ids.count(PAD) < 8
    assert sum(len(r[0]) for r in packed["train"]) == report["tokens"] + report["pad_tokens"]
    # a validation share splits by row, stable across runs
    rows = [(b"r%d" % i, {"messages": trajectory(2)}) for i in range(200)]
    packed, report = cp_pack.pack(rows, render, seq_length=256, multiple=8, pad_id=PAD, valid_ratio=0.25)
    again, _ = cp_pack.pack(rows, render, seq_length=256, multiple=8, pad_id=PAD, valid_ratio=0.25)
    valid = sum(len(starts) for _, _, starts in packed["valid"])
    assert packed == again and 25 < valid < 75 and valid + sum(len(r[2]) for r in packed["train"]) == 200


def test_pack_stores_the_loss_mask_for_the_labels_as_data_prep_does():
    # Megatron-Bridge's packed collate trains label input_ids[j+1] where loss_mask[j] is set (data_prep.py aligns its
    # masks so): every assistant token is a label and nothing else is, the first one included.
    packed, report = cp_pack.pack([(b"r", {"messages": trajectory(3)})], render, seq_length=256, multiple=8, pad_id=PAD)
    [(input_ids, loss_mask, starts)] = packed["train"]
    assert starts == [0] and (len(input_ids) - 1) % 8 == 0
    labels = [j for j in range(len(input_ids) - 1) if loss_mask[j]]
    assert labels == [j for j in range(len(input_ids) - 1) if input_ids[j + 1] == 3] and loss_mask[-1] == 0
    assert cp_pack.align_loss_mask([0, 0, 1, 1, 0]) == [0, 1, 1, 0, 0] and cp_pack.align_loss_mask([]) == []
    assert report["loss_tokens"] == len(labels) == 30


def test_first_fit_shuffle_respects_the_capacity():
    lengths = [17, 33, 9, 120, 64, 1, 255, 8] * 5
    bins = cp_pack.first_fit_shuffle(lengths, 256, 42)
    assert sorted(i for b in bins for i in b) == list(range(len(lengths)))
    assert all(sum(lengths[i] for i in b) <= 256 for b in bins)
    assert bins == cp_pack.first_fit_shuffle(lengths, 256, 42) != cp_pack.first_fit_shuffle(lengths, 256, 7)


def test_main_writes_the_splits_and_the_report(tmp_path, monkeypatch, capsys):
    rows = tmp_path / "rows.jsonl"
    rows.write_text("".join(json.dumps({"messages": trajectory(t)}) + "\n" for t in (1, 2, 30)))
    written = {}
    monkeypatch.setattr(cp_pack, "write_parquet", lambda path, packed: written.setdefault(path, packed))
    out = tmp_path / "pack"
    assert cp_pack.main(["--input", str(rows), "--output", str(out), "--seq-length", "256", "--context-parallel", "2"],
                        renderer=(render, PAD)) == 0
    report = json.loads((out / cp_pack.REPORT).read_text())
    assert list(written) == [out / "splits/train/shard_000000.parquet"]
    assert report["pad_multiple"] == 8 and report["tail"] == 1 and report["train_data"] == str(out / "splits/train")
    assert json.loads(capsys.readouterr().out)["whole"] == 2
    # an existing pack directory is never overwritten
    with pytest.raises(SystemExit, match="not empty"):
        cp_pack.main(["--input", str(rows), "--output", str(out), "--seq-length", "256"], renderer=(render, PAD))
    # nothing fits: no split is written
    with pytest.raises(SystemExit, match="no row fits"):
        cp_pack.main(["--input", str(rows), "--output", str(tmp_path / "none"), "--seq-length", "16"],
                     renderer=(render, PAD))


def test_parquet_has_data_preps_schema(tmp_path):
    pq = pytest.importorskip("pyarrow.parquet")
    path = tmp_path / "splits/train/shard_000000.parquet"
    cp_pack.write_parquet(path, [([1, 2, 3, PAD, PAD], [0, 1, 1, 0, 0], [0]), ([4, 5], [1, 1], [0, 1])])
    table = pq.read_table(path)
    assert [(f.name, str(f.type)) for f in table.schema] == [
        ("input_ids", "list<element: int32>"), ("loss_mask", "list<element: uint8>"), ("seq_start_id", "list<element: int32>")]
    assert table.to_pydict()["seq_start_id"] == [[0], [0, 1]]


def test_sft_config_names_the_pack_command_for_its_layout(tmp_path, capsys):
    """control.py sft-config prints the one cp_pack.py command for its length and topology, and cp_pack.py accepts it."""
    manifest = tmp_path / "training-data.jsonl"
    manifest.write_text("{}\n" * 100)
    base = ["sft-config", "--train-data", str(tmp_path / "pack/splits/train"), "--manifest", str(manifest),
            "--pretrained-checkpoint", "/tmp/base", "--run-dir", "/tmp/run", "--output", str(tmp_path / "sft.yaml")]
    for seq, cp, multiple in ((32768, 1, 2), (65536, 2, 8), (131072, 4, 16)):
        assert control.main(base + ["--seq-length", str(seq)]) == 0
        command = json.loads(capsys.readouterr().out)["pack"]
        argv = shlex.split(command)
        assert argv[0] == "/opt/venvs/data/bin/python" and argv[1].endswith("/cp_pack.py")
        args = cp_pack.parse([a.replace("ROWS.jsonl", "rows.jsonl") for a in argv[2:]])
        assert (args.seq_length, args.context_parallel, args.tensor_parallel) == (seq, cp, 2)
        assert cp_pack.pad_multiple(args.context_parallel, args.tensor_parallel, not args.no_sequence_parallel) == multiple


def test_list_contents_render_as_the_judge_renders_them():
    # OpenHands sends user and tool contents as lists of text parts; vLLM's "string" content format joins them
    # with a newline before the template sees them, so the packer must too (not render the list's Python text).
    msgs = [{"role": "user", "content": [{"type": "text", "text": "a"}, {"type": "text", "text": "b"}]},
            {"role": "assistant", "content": "x"},
            {"role": "tool", "content": [{"type": "text", "text": "out"}], "tool_call_id": "1"},
            {"role": "user", "content": "plain"}]
    flat = cp_pack.flatten_content(msgs)
    assert [m["content"] for m in flat] == ["a\nb", "x", "out", "plain"] and flat[2]["tool_call_id"] == "1"
    assert msgs[0]["content"][0]["text"] == "a"  # the input is not changed


def test_weight_zero_assistant_turns_carry_no_loss():
    """An assistant message with weight 0 keeps its chunk (same text, so same ids) but not the loss role."""
    def chunks(*roles):
        return [{"role": r, "content": r[0]} for r in roles]

    msgs = [{"role": "system", "content": "s"}, {"role": "user", "content": "u"},
            {"role": "assistant", "content": "a1", "weight": 0}, {"role": "tool", "content": "t"},
            {"role": "assistant", "content": "a2"}]
    # without reasoning: one chunk per message, all assistant messages mapped in order
    out = cp_pack.weighted_chunks(chunks("system", "user", "assistant", "tool", "assistant"), msgs, split=False)
    assert [c["role"] for c in out] == ["system", "user", "assistant_weight_0", "tool", "assistant"]
    assert [c["content"] for c in out] == ["s", "u", "a", "t", "a"]
    # with reasoning (split at user messages): only the assistant messages after the sub sequence's last user
    nudged = msgs[:4] + [{"role": "user", "content": "nudge"}, {"role": "assistant", "content": "a3", "weight": 0}]
    out = cp_pack.weighted_chunks(chunks("system", "user", "assistant"), nudged, split=True)
    assert [c["role"] for c in out] == ["system", "user", "assistant_weight_0"]
    with pytest.raises(cp_pack.Skip):
        cp_pack.weighted_chunks(chunks("system", "user", "assistant"), msgs, split=False)
    with pytest.raises(cp_pack.Skip):
        cp_pack.weight_of({"role": "assistant", "weight": 0.5})
    rows = [(b"r", {"messages": msgs})]
    _, report = cp_pack.pack(rows, render, seq_length=64, multiple=1, pad_id=PAD)
    assert report["weight_0_messages"] == 1


def test_inline_think_rows_are_skipped():
    """Reasoning inline in an assistant content (``<think>R</think>``) is the form data_prep.py's renderer
    misrenders (a silent mask shift or a failed row): cp_pack skips such a row and counts it by reason."""
    field = [{"role": "user", "content": "u"}, {"role": "assistant", "content": "a", "reasoning_content": "r"}]
    inline = [{"role": "user", "content": "u"}, {"role": "assistant", "content": "<think>r</think>\na"}]
    assert not cp_pack.inline_think(field) and cp_pack.inline_think(inline)
    assert cp_pack.inline_think([{"role": "assistant", "content": "a</think>"}])
    assert not cp_pack.inline_think([{"role": "tool", "content": "<think>"}, {"role": "assistant", "content": None}])

    def guarded(messages, tools=None):
        if cp_pack.inline_think(messages):
            raise cp_pack.Skip("inline think tags in assistant content")
        return render(messages, tools)

    rows = [(b"field", {"messages": field}), (b"inline", {"messages": inline})]
    _, report = cp_pack.pack(rows, guarded, seq_length=64, multiple=1, pad_id=PAD)
    assert report["skipped"] == 1 and report["skip_reasons"] == {"inline think tags in assistant content": 1}
    assert "if inline_think(messages):" in Path(cp_pack.__file__).read_text()
