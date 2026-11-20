#!/usr/bin/env python3
"""Operator tool: the baked pool rows the Judge refuses as unchanged samples.

The image build screens the pool with the data policy's public screens, but
the protected n-gram screen runs only in the Judge (its table never enters
the image), so the build left in rows that the Judge's data gate refuses as
``data_boundary`` rule ``protected_text`` (readiness C3: 60 of the 36711
nano_v3 rows of Nemotron-SWE-v1 r2e_gym alone, so the default SFT control
and any large mix of pool rows came back candidate_invalid). This tool runs
the Judge's own sample screen (tests/integrity.py ``_screen``, unchanged, on
the sample file an agent would submit for the row: its canonical JSON) over
every row of a built image's pool and writes environment/pool-excluded.json;
the next build leaves those rows out of the pool and the source index
(build_assets.py, reason protected_text). The pool is a pure function of the
pinned files, so the previous image's pool is the next one's.

Run it inside the task image with the Judge's flags and the repository's
tests bound read only (setup bound for this file), from the task root, with
a node local scratch directory at /tmp (each worker writes the row it
screens there; under --containall the container's own /tmp is a 64 MiB
tmpfs, and pool rows reach 98 MiB):

    apptainer exec --net --network none --containall --cleanenv --no-eval \\
        --bind tests:/tests:ro --bind setup:/setup:ro --bind OUT:/out --bind SCRATCH:/tmp IMAGE.sif \\
        /opt/venvs/nel/bin/python -I -B /setup/gen_pool_exclusions.py --workers N --out /out/pool-excluded.json

then copy OUT/pool-excluded.json to environment/. Rerun it whenever the
benchmark part of the protected table (below) or the pool changes;
``build.py check-context --official`` and setup/static_check.py refuse a
list made with another benchmark part. ``--limit`` screens the first rows
of each split only and writes an incomplete list (a stage build may use it;
the official build refuses it).

The list records ``protected_benchmark_sha256``, the digest of the
table's benchmark part (``build.protected_benchmark_sha256``), and the
checks compare that: a change of the task's own documents rebuilds the
table but keeps the list valid. ``--rebase LIST --from-table OLD --out
FILE`` updates a list made with an earlier table (``OLD``, whose sha256 the
list records) to the current one when their benchmark parts are equal, and
refuses otherwise (with --rebase no screening runs). Both --merge and
--rebase run on the operator host from the task root, with the
repository's tests/:

    python3 setup/gen_pool_exclusions.py --rebase LIST --from-table OLD.bin --out environment/pool-excluded.json

The whole pool is about 24 CPU hours (readiness C4: 238.7 GB at 2.8 MB/s
per process; 2.0 h as 6 jobs of 2 processes, 27 min as one job of 60).
Where jobs get only a few CPUs, ``--shard K/N`` screens the K-th of N
interleaved parts of the byte ranges (K from 0) into a partial list,
and ``--merge PART ... --out FILE`` joins the N parts, after checking that
they were made with the same table, policy and pool and cover every part
once, into the complete list (with --merge no screening runs, so it needs
neither the image nor the tests bind).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import multiprocessing
import os
from pathlib import Path
import sys
import time

# The Judge's tests/: /tests inside the image (setup bound at /setup), the
# repository's own tests/ on the operator host (--merge and --rebase).
TESTS = Path(os.environ.get("D153_TESTS", Path(__file__).resolve().parents[1] / "tests"))
POOL = Path(os.environ.get("D153_POOL", "/opt/assets/pool"))
POOL_REPORT = Path(os.environ.get("D153_POOL_REPORT", "/opt/assets/pool-report.json"))
SCRATCH = Path(os.environ.get("D153_SCRATCH", "/tmp"))
CHUNK = 64 << 20  # bytes of a pool file per job

_STATE = {}


def integrity_module():
    if str(TESTS) not in sys.path:
        sys.path.insert(0, str(TESTS))
    import integrity  # noqa: PLC0415  (the Judge's module)
    return integrity


def _init(policy_data, table):
    integrity = integrity_module()
    integrity._screen_init(str(table), None, policy_data, [], str(POOL))
    _STATE.update(integrity=integrity, sample=SCRATCH / f"d153-pool-exclusion-{os.getpid()}.json")


def screen_chunk(job):
    """(split key, rows screened, [(row_sha256, code)]) of one byte range of one pool file."""
    path, start, end, limit = job
    integrity, sample = _STATE["integrity"], _STATE["sample"]
    split = str(Path(path).relative_to(POOL).with_suffix(""))
    refused, count = [], 0
    with open(path, "rb") as stream:
        stream.seek(start)
        while stream.tell() < end and (limit is None or count < limit):
            line = stream.readline()
            if not line:
                break
            wrapper = json.loads(line)
            raw = integrity.canonical_json(wrapper["record"])
            row_sha = hashlib.sha256(raw.encode()).hexdigest()
            if row_sha != wrapper["source"]["row_sha256"]:
                raise RuntimeError(f"{split}: a pool row differs from its index hash")
            sample.write_text(raw, encoding="utf-8")
            _, code = integrity._screen((count, str(sample), False, ()))  # kind source: native screens and the table
            count += 1
            if code:
                refused.append((row_sha, code))
    return split, count, refused


def jobs(pool, limit=None):
    """Byte ranges of every pool file, each ending at a line end (one range per file with --limit)."""
    for path in sorted(pool.rglob("*.jsonl")):
        size = path.stat().st_size
        if limit is not None:
            yield (str(path), 0, size, limit)
            continue
        start = 0
        with open(path, "rb") as stream:
            while start < size:
                stream.seek(min(start + CHUNK, size))
                if stream.tell() < size:
                    stream.readline()
                end = stream.tell()
                yield (str(path), start, end, None)
                start = end


def sha256_file(path):
    with open(path, "rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


ABOUT = ("Rows of the baked pool that the Judge's data gate refuses as unchanged samples (tests/integrity.py "
         "_screen with its protected n-gram table), by canonical row sha256; build_assets.py leaves them "
         "out. Written by setup/gen_pool_exclusions.py; rerun it whenever the table or the pool changes.")
IDENTITY_KEYS = ("protected_table_sha256", "protected_benchmark_sha256", "data_policy_sha256", "pool_report_sha256")


def benchmark_sha256(table):
    """build.protected_benchmark_sha256 of the table, with the Judge's reader
    (the same lines: settings, then every fingerprint of every item outside
    the group ``agent`` with its group, source, rule, chunk and size)."""
    integrity = integrity_module()
    data = integrity.ProtectedTable.read(table)
    keys = ("scheme", "k_bytes", "winnow_window", "key_hex", "thresholds", "generic_min_groups",
            "min_distinct_bytes", "chunk_bytes")
    settings = json.dumps({k: data.header.get(k) for k in keys}, sort_keys=True, separators=(",", ":"))
    meta = data.item_meta
    lines = sorted("%s\t%s\t%s\t%s\t%d\t%016x" % (m["group"], m["source"], m["rule"], m["chunk"], m["n"], fp)
                   for fp, m in ((fp, meta[item]) for fp, item in zip(data.fps, data.items)) if m["group"] != "agent")
    return hashlib.sha256("\n".join([settings, *lines]).encode()).hexdigest()


def rebase(listing, old_table, table=None):
    """The list made with ``old_table``, valid for the current table when
    their benchmark parts are equal (only the task's documents changed)."""
    table = table or TESTS / "assets" / "protected-shingles.bin"
    if listing.get("protected_table_sha256") != sha256_file(old_table):
        raise SystemExit("gen_pool_exclusions: --from-table is not the table the list was made with")
    old, new = benchmark_sha256(old_table), benchmark_sha256(table)
    if old != new:
        raise SystemExit("gen_pool_exclusions: the benchmark part of the protected table changed; screen the pool again")
    return dict(listing, protected_table_sha256=sha256_file(table), protected_benchmark_sha256=new,
                rebased_from=listing.get("protected_table_sha256"))


def parse_shard(text):
    """(index, count) of ``K/N`` with 0 <= K < N."""
    try:
        index, count = (int(x) for x in text.split("/"))
    except ValueError:
        raise argparse.ArgumentTypeError("--shard takes K/N, for example 0/8") from None
    if not 0 <= index < count:
        raise argparse.ArgumentTypeError("--shard K/N needs 0 <= K < N")
    return index, count


def generate(workers, limit=None, shard=None):
    integrity = integrity_module()
    table = TESTS / "assets" / "protected-shingles.bin"
    policy = integrity.Policy.load(TESTS / "assets" / "data-policy.json")
    started = time.time()
    counts, rows = {}, {}
    work = list(jobs(POOL, limit))
    total = len(work)
    if shard is not None:
        work = [job for number, job in enumerate(work) if number % shard[1] == shard[0]]

    def add(results):
        for split, count, refused in results:
            entry = counts.setdefault(split, {"screened": 0, "refused": {}})
            entry["screened"] += count
            for row_sha, code in refused:
                entry["refused"][code] = entry["refused"].get(code, 0) + 1
                rows[row_sha] = code

    if workers <= 1:
        _init(policy.data, table)
        add(map(screen_chunk, work))
    else:
        with multiprocessing.get_context("fork").Pool(workers, initializer=_init, initargs=(policy.data, table)) as pool:
            add(pool.imap_unordered(screen_chunk, work))
    result = {"format": 1, "complete": limit is None and shard is None, "about": ABOUT,
              "protected_table_sha256": sha256_file(table), "protected_benchmark_sha256": benchmark_sha256(table),
              "data_policy_sha256": sha256_file(TESTS / "assets" / "data-policy.json"),
              "pool_report_sha256": sha256_file(POOL_REPORT) if POOL_REPORT.is_file() else None,
              "screened": sum(e["screened"] for e in counts.values()), "seconds": round(time.time() - started, 1),
              "codes": {code: sum(1 for c in rows.values() if c == code) for code in sorted(set(rows.values()))},
              "splits": dict(sorted(counts.items())), "rows": sorted(rows)}
    if shard is not None:
        # a part of the whole: --merge joins the parts into the complete list
        result.update(shard={"index": shard[0], "count": shard[1], "jobs": len(work), "jobs_total": total,
                             "limit": limit}, row_codes=dict(sorted(rows.items())))
    return result


def merge(parts):
    """The complete list from the N parts of one sharded run (every part once,
    the same table, policy and pool, no --limit)."""
    if not parts:
        raise SystemExit("gen_pool_exclusions: --merge needs the part files")
    shards = [part.get("shard") for part in parts]
    if any(not isinstance(s, dict) or s.get("limit") is not None for s in shards):
        raise SystemExit("gen_pool_exclusions: every part must come from --shard K/N without --limit")
    count = shards[0]["count"]
    if sorted(s["index"] for s in shards) != list(range(count)) or any(s["count"] != count for s in shards):
        raise SystemExit(f"gen_pool_exclusions: the parts do not cover 0/{count} to {count - 1}/{count} once each")
    if len({s["jobs_total"] for s in shards}) != 1 or sum(s["jobs"] for s in shards) != shards[0]["jobs_total"]:
        raise SystemExit("gen_pool_exclusions: the parts were planned over different pools")
    for key in IDENTITY_KEYS:
        if len({part.get(key) for part in parts}) != 1:
            raise SystemExit(f"gen_pool_exclusions: the parts differ in {key}")
    rows, splits = {}, {}
    for part in parts:
        rows.update(part["row_codes"])
        for split, entry in part["splits"].items():
            merged = splits.setdefault(split, {"screened": 0, "refused": {}})
            merged["screened"] += entry["screened"]
            for code, number in entry["refused"].items():
                merged["refused"][code] = merged["refused"].get(code, 0) + number
    return {"format": 1, "complete": True, "about": ABOUT, **{key: parts[0].get(key) for key in IDENTITY_KEYS},
            "screened": sum(part["screened"] for part in parts),
            "seconds": round(sum(part["seconds"] for part in parts), 1),
            "codes": {code: sum(1 for c in rows.values() if c == code) for code in sorted(set(rows.values()))},
            "splits": dict(sorted(splits.items())), "rows": sorted(rows)}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--workers", type=int, default=os.cpu_count() or 1)
    parser.add_argument("--limit", type=int, help="screen only the first N rows of each split (an incomplete list)")
    parser.add_argument("--shard", type=parse_shard, help="K/N: screen only the K-th of N parts (a partial list)")
    parser.add_argument("--merge", type=Path, nargs="+", help="join the part files of a --shard run (no screening)")
    parser.add_argument("--rebase", type=Path, help="a list made with an earlier table (with --from-table)")
    parser.add_argument("--from-table", type=Path, help="the earlier table the --rebase list was made with")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    if args.rebase:
        if args.from_table is None:
            parser.error("--rebase needs --from-table")
        result = rebase(json.loads(args.rebase.read_text()), args.from_table)
    elif args.merge:
        result = merge([json.loads(path.read_text()) for path in args.merge])
    else:
        result = generate(args.workers, args.limit, args.shard)
    args.out.write_text(json.dumps(result, indent=1, sort_keys=True) + "\n")
    print(json.dumps({k: v for k, v in result.items() if k not in ("rows", "splits", "about", "row_codes")}),
          flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
