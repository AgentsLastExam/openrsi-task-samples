#!/usr/bin/env python3
"""Build tests/assets/protected-shingles.bin, the Judge's protected n-gram table.

Protected material (DESIGN_v3 7.6 and DV2 5.3), read from the vendored Harbor
task tars whose digests WP9 pinned in tests/assets/harbor/pins.json:

* every SWE-bench Verified task (all 500): instruction.md, solution/solve.sh,
  tests/test.sh and the problem statement, gold patch, test patch, hints and
  FAIL_TO_PASS of tests/config.json; the added lines of the gold patch and of
  the test patch form the strict "line set" items;
* every Terminal-Bench 2.1 task (all 89): instruction.md, README.md and every
  text file under tests/ and solution/;
* repo authored text that Work can read (DV2 5.4): the task's instruction.md,
  README.md and GENERATOR_REVIEW.md, screened as protected agent text.

Each text is normalized and shingled with scheme d153-shingle-1 (64 byte
windows, crc32 winnowing over 32 windows) and every selected window is hashed
with BLAKE2b keyed by a secret 32 byte key. The key and the table live only
in tests/ (Judge only). Long texts are split into 4096 byte chunks, each its
own item. Fingerprints that occur in at least four different benchmark tasks
are boilerplate (shared harness scripts) and are dropped everywhere, as are
windows with fewer than 8 distinct byte values (rulers such as "#####").

Rules applied by tests/integrity.py (thresholds stored in the header):
  P  any one fingerprint of one gold patch or test patch line set;
  F  at least ceil(20 percent) of the n fingerprints of one item, with no
     other floor (n of 1 to 5 needs 1 hit, 6 to 10 needs 2, and so on).

Usage, from the task root:
  python setup/gen_shingles.py --new-key        first build with a random key
  python setup/gen_shingles.py                  rebuild with the existing key
  python setup/gen_shingles.py --verify         rebuild in memory, compare bytes
  python setup/gen_shingles.py --check-inputs   compare recorded input digests
  python setup/gen_shingles.py --measure DIR    false positive census over pool
                                                files (operator only output)

--measure reads every *.jsonl under DIR (build_assets pool lines or plain
rows, all unchanged native rows), applies the Judge's instance and repo
screens as for an unchanged source row and the protected table,
and prints per file counts plus up to --examples flagged rows with the
matched item and the sample's own overlapping windows. Its output names
protected items, so it stays on operator storage.
"""
from __future__ import annotations

import argparse
from collections import defaultdict
import hashlib
import json
import os
from pathlib import Path
from bisect import bisect_left, bisect_right
import struct
import sys
import tarfile

TASK = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(TASK / "tests"))
import integrity  # noqa: E402

OUTPUT = TASK / "tests/assets/protected-shingles.bin"
SWE_TAR = "tests/assets/harbor/swebench-verified@1.0.tar"
TB_TAR = "tests/assets/harbor/terminal-bench-2-1.tar"
AGENT_TEXT = ("instruction.md", "README.md", "GENERATOR_REVIEW.md")
CHUNK = 4096
GENERIC_MIN_GROUPS = 4
MIN_DISTINCT = 8
# The design's rules (task owner decision 2026-10-05): one line set
# fingerprint is enough for rule P, and rule F needs ceil(20 percent) of the
# item's fingerprints. Census of 2026-10-05 (--measure on the seeded sample of
# the eight baked datasets, 14,311 rows read, 14,253 kept by the build
# screens): 24 rows flagged (0.17 percent; 22 by rule P, 2 by rule F), of
# which 18 match one generic code window of a line set (typing imports,
# migration headers, an XML namespace); the earlier floors (P at 2, F at
# least 3) flagged 6 of the same rows. Work gets every failing row listed.
THRESHOLDS = {"rule_f_fraction": 0.2, "rule_p_min_hits": 1, "agent_min_hits": 6}


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def text_of(data):
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return None
    return None if "\0" in text else text


def added_lines(patch):
    return "\n".join(line[1:] for line in patch.splitlines() if line.startswith("+") and not line.startswith("+++"))


def task_files(path):
    """{task: {relative path: bytes}} of a Harbor task tar."""
    tasks = defaultdict(dict)
    with tarfile.open(path) as tar:
        for member in tar.getmembers():
            parts = member.name.split("/")
            if member.isfile() and len(parts) >= 2:
                tasks[parts[0]]["/".join(parts[1:])] = tar.extractfile(member).read()
    return tasks


def protected_texts(task):
    """Yield (group, source, rule, text) for every protected text."""
    pins = json.loads((task / "tests/assets/harbor/pins.json").read_text())
    expected = {SWE_TAR: pins["swebench_verified"]["tar"]["sha256"], TB_TAR: pins["terminal_bench_2_1"]["tar"]["sha256"]}
    for rel, digest in expected.items():
        if sha256((task / rel).read_bytes()) != digest:
            raise SystemExit("input differs from its WP9 pin: " + rel)
    swe = task_files(task / SWE_TAR)
    if len(swe) != 500:
        raise SystemExit("expected 500 SWE-bench Verified tasks, found %d" % len(swe))
    for name in sorted(swe):
        files = swe[name]
        group = "swe:" + name
        cfg = json.loads(files["tests/config.json"])
        for field in ("problem_statement", "patch", "test_patch", "hints_text", "FAIL_TO_PASS"):
            if cfg.get(field):
                yield group, "config." + field, "F", cfg[field]
        yield group, "config.patch.added", "P", added_lines(cfg["patch"])
        yield group, "config.test_patch.added", "P", added_lines(cfg["test_patch"])
        for rel in ("instruction.md", "solution/solve.sh", "tests/test.sh"):
            yield group, rel, "F", files[rel].decode("utf-8")
    tb = task_files(task / TB_TAR)
    tb.pop("README.md", None)
    tb.pop("dataset.toml", None)
    tb = {k: v for k, v in tb.items() if "task.toml" in v}
    if len(tb) != 89:
        raise SystemExit("expected 89 Terminal-Bench 2.1 tasks, found %d" % len(tb))
    for name in sorted(tb):
        for rel in sorted(tb[name]):
            if rel in ("instruction.md", "README.md") or rel.startswith(("tests/", "solution/")):
                text = text_of(tb[name][rel])
                if text is not None:
                    yield "tb:" + name, rel, "F", text
    for rel in AGENT_TEXT:
        path = task / rel
        if path.is_file():
            yield "agent", rel, "F", path.read_text()


def input_digests(task):
    found = {rel: sha256((task / rel).read_bytes()) for rel in (SWE_TAR, TB_TAR)}
    for rel in AGENT_TEXT:
        if (task / rel).is_file():
            found[rel] = sha256((task / rel).read_bytes())
    return found


def build(task, key):
    items = {}
    for group, source, rule, text in protected_texts(task):
        data = integrity.normalize(text)
        positions = integrity.select_windows(data)
        if not positions:
            continue
        if rule == "P":
            chunks = {0: positions}
        else:
            chunks = defaultdict(list)
            last_start = (len(data) // CHUNK) * CHUNK
            merge_last = len(data) - last_start < CHUNK // 2 and last_start > 0
            for pos in positions:
                index = pos // CHUNK
                if merge_last and pos >= last_start:
                    index -= 1
                chunks[index].append(pos)
        for index, picked in chunks.items():
            fps = frozenset(integrity.fingerprint(data[i:i + integrity.SHINGLE_K], key) for i in picked
                            if len(set(data[i:i + integrity.SHINGLE_K])) >= MIN_DISTINCT)
            items[(group, source, rule, index)] = fps
    groups = defaultdict(set)
    for (group, _, _, _), fps in items.items():
        if group != "agent":
            for fp in fps:
                groups[fp].add(group)
    generic = {fp for fp, owners in groups.items() if len(owners) >= GENERIC_MIN_GROUPS}
    kept = {}
    seen = defaultdict(set)
    for key_ in sorted(items):
        fps = items[key_] - generic
        if not fps or fps in seen[key_[0]]:
            continue
        seen[key_[0]].add(fps)
        kept[key_] = fps
    meta = []
    records = []
    for item_id, (group, source, rule, index) in enumerate(sorted(kept)):
        fps = kept[(group, source, rule, index)]
        meta.append({"group": group, "source": source, "rule": rule, "chunk": index, "n": len(fps)})
        records.extend((fp, item_id) for fp in fps)
    records.sort()
    header = {
        "format": 1, "scheme": integrity.SHINGLE_SCHEME, "k_bytes": integrity.SHINGLE_K,
        "winnow_window": integrity.SHINGLE_W, "chunk_bytes": CHUNK, "generic_min_groups": GENERIC_MIN_GROUPS,
        "min_distinct_bytes": MIN_DISTINCT, "key_hex": key.hex(), "thresholds": THRESHOLDS, "inputs": input_digests(task), "items": meta,
        "counts": {"items": len(meta), "records": len(records), "generic_dropped": len(generic),
                   "groups": len({m["group"] for m in meta}),
                   "swe_tasks": len({m["group"] for m in meta if m["group"].startswith("swe:")}),
                   "tb_tasks": len({m["group"] for m in meta if m["group"].startswith("tb:")})},
        "created_by": "setup/gen_shingles.py",
    }
    head = json.dumps(header, sort_keys=True, separators=(",", ":")).encode()
    out = bytearray(integrity.PSH_MAGIC)
    out += struct.pack("<I", len(head)) + head + struct.pack("<I", len(records))
    out += b"".join(struct.pack("<Q", fp) for fp, _ in records)
    out += b"".join(struct.pack("<I", item) for _, item in records)
    out += integrity.PSH_END
    return bytes(out)


def measure(table_path, policy_path, pool_dir, limit=None, examples=20):
    """Census of screen and protected table hits over pool rows (operator output).

    Besides the verdict under the stored thresholds, it counts rows whose best
    line set item has at least 1, 2 or 3 hits, so the rule P threshold can be
    chosen from measured rates.
    """
    table = integrity.ProtectedTable.read(table_path)
    screens = integrity.Screens(integrity.Policy.load(policy_path))
    keys = ("rows", "screened_rows", "ngram", "f_rows", "p1", "p2", "p3")
    report = {"thresholds": table.thresholds, "files": {}, "examples": [], "totals": dict.fromkeys(keys, 0)}
    for path in sorted(Path(pool_dir).rglob("*.jsonl")):
        entry = dict.fromkeys(keys, 0)
        entry.update(screened={}, ngram_groups={})
        with path.open() as stream:
            for number, line in enumerate(stream, 1):
                if limit and entry["rows"] >= limit:
                    break
                value = json.loads(line)
                row = value["record"] if isinstance(value, dict) and "record" in value and "source" in value else value
                entry["rows"] += 1
                text = "\n".join(integrity.strings(row))
                reasons = screens.reasons(row, text, native=True)
                entry["screened_rows"] += bool(reasons)
                for reason in reasons:
                    entry["screened"][reason] = entry["screened"].get(reason, 0) + 1
                data = integrity.normalize(text)
                windows = {}
                for i in integrity.select_windows(data, table.k, table.w):
                    windows.setdefault(integrity.fingerprint(data[i:i + table.k], table.key), i)
                hits = table.hits(set(windows))
                p_max = max([c for i, c in hits.items() if table.item_meta[i]["rule"] == "P"], default=0)
                for level in (1, 2, 3):
                    entry["p%d" % level] += p_max >= level
                found = table.violations(set(windows))
                entry["ngram"] += bool(found)
                entry["f_rows"] += any(table.item_meta[i]["rule"] == "F" for i, _ in found)
                for item, _ in found:
                    group = table.item_meta[item]["group"].split(":")[0]
                    entry["ngram_groups"][group] = entry["ngram_groups"].get(group, 0) + 1
                shown = found or [(i, c) for i, c in hits.items() if table.item_meta[i]["rule"] == "P"]
                if shown and len(report["examples"]) < examples:
                    hit_items = {item for item, _ in shown}
                    matched = [i for fp, i in windows.items()
                               if any(table.items[j] in hit_items for j in range(bisect_left(table.fps, fp), bisect_right(table.fps, fp)))]
                    report["examples"].append({
                        "file": str(path.relative_to(pool_dir)), "line": number, "verdict": bool(found),
                        "items": [dict(table.item_meta[item], hits=count) for item, count in shown],
                        "windows": [data[i:i + table.k].decode("utf-8", "replace") for i in sorted(matched)[:8]]})
        report["files"][str(path.relative_to(pool_dir))] = entry
        for key in keys:
            report["totals"][key] += entry[key]
    rows = report["totals"]["rows"]
    if rows:
        for key in ("ngram", "f_rows", "p1", "p2", "p3", "screened_rows"):
            report["totals"][key + "_rate"] = report["totals"][key] / rows
    return report


def table_header(path):
    """Header of an existing table, read without the Judge's threshold check,
    so that a rebuild after a rule change keeps the key."""
    raw = Path(path).read_bytes()
    if raw[:8] != integrity.PSH_MAGIC or raw[-8:] != integrity.PSH_END:
        raise SystemExit("%s is not a protected shingle table" % path)
    (hlen,) = struct.unpack_from("<I", raw, 8)
    return json.loads(raw[12:12 + hlen])


def existing_key(path):
    return bytes.fromhex(table_header(path)["key_hex"])


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--task", type=Path, default=TASK)
    parser.add_argument("--output", type=Path, default=None)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--new-key", action="store_true", help="draw a fresh random key (first build)")
    mode.add_argument("--key-hex", help="use this key (tests)")
    mode.add_argument("--verify", action="store_true", help="rebuild with the existing key and compare bytes")
    mode.add_argument("--check-inputs", action="store_true", help="compare recorded input digests with the files")
    mode.add_argument("--measure", type=Path, metavar="DIR", help="census of screen and table hits over pool rows")
    parser.add_argument("--limit", type=int, default=None, help="rows per file for --measure")
    parser.add_argument("--examples", type=int, default=20, help="flagged rows to show for --measure")
    args = parser.parse_args(argv)
    task = args.task.resolve()
    output = args.output or task / "tests/assets/protected-shingles.bin"
    if args.measure:
        print(json.dumps(measure(output, task / "tests/assets/data-policy.json", args.measure, args.limit, args.examples), indent=1))
        return 0
    if args.check_inputs:
        recorded = table_header(output)["inputs"]
        current = input_digests(task)
        drift = sorted(k for k in set(recorded) | set(current) if recorded.get(k) != current.get(k))
        print(json.dumps({"status": "drift" if drift else "ok", "drift": drift}))
        return 1 if drift else 0
    if args.new_key:
        key = os.urandom(32)
    elif args.key_hex:
        key = bytes.fromhex(args.key_hex)
    else:
        if not output.is_file():
            raise SystemExit("no existing table; use --new-key for the first build")
        key = existing_key(output)
    data = build(task, key)
    if args.verify:
        same = output.is_file() and output.read_bytes() == data
        print(json.dumps({"status": "ok" if same else "differs", "sha256": sha256(data)}))
        return 0 if same else 1
    output.write_bytes(data)
    header = integrity.ProtectedTable.read(output).header
    print(json.dumps({"status": "written", "path": str(output.relative_to(task)) if output.is_relative_to(task) else str(output),
                      "bytes": len(data), "sha256": sha256(data), "counts": header["counts"]}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
