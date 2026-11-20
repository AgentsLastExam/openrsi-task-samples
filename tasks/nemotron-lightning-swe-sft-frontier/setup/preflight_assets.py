#!/usr/bin/env python3
"""Preflight of the baked data pool before an image build (build_assets.py).

Run with the data venv stack (the datasets, pyarrow, pandas,
huggingface-hub and fsspec versions that environment/locks/nemotron-uv.lock
pins) and network access to the Hub, from any directory:

  python setup/preflight_assets.py                  every baked dataset
  python setup/preflight_assets.py --dataset NAME   only NAME (repeatable)
  python setup/preflight_assets.py --json PATH      also write the report

For every baked dataset of environment/sources.json at its pinned revision,
every configuration and split that the build pools and every data file of
them, the preflight opens the file the way the build opens it and reads its
first block through the build's own code (build_assets.HfHub and the JSON
lines reader):

* a JSON lines file: its first batch (10 MiB completed to the end of the
  line, decompressed for a .jsonl.gz file) through json_batch_rows, the
  function that reads every batch in the build, and those rows through
  pool_split into a scratch pool. The line reports the rows, whether the
  batch is typed as pyarrow types it or keeps its rows as parsed (a batch
  pyarrow cannot type) and the rows the screens keep.
* a parquet file: its footer through a pyarrow dataset fragment, the first
  step of the datasets parquet loader, and its schema as datasets features.
  Each parquet file of these datasets is one row group of about 50 to 180
  MB, so its rows are not read here.

Every file gets a PASS or FAIL line; a FAIL names the dataset, the
configuration, the split, the file and the error. The exit status is 0 when
every file passes, 1 when a dataset or file fails and 2 when the installed
stack differs from the lock or sources.json and data-policy.json disagree.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import importlib.metadata
import importlib.util
import json
import shutil
import sqlite3
import sys
import tempfile
import time
import tomllib
from pathlib import Path

sys.dont_write_bytecode = True

TASK = Path(__file__).resolve().parents[1]
ENV = TASK / "environment"
LOCK = ENV / "locks" / "nemotron-uv.lock"
# The data venv packages whose code reads the baked datasets.
STACK = ("datasets", "pyarrow", "pandas", "huggingface-hub", "fsspec")
JOBS = 16


def load_build_assets(path=None):
    spec = importlib.util.spec_from_file_location("d153_preflight_build_assets", path or ENV / "tools" / "build_assets.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def stack_problems(lock=LOCK, version=importlib.metadata.version):
    """Installed versions of STACK that the lock does not pin."""
    pinned = {}
    for package in tomllib.loads(Path(lock).read_text())["package"]:
        pinned.setdefault(package["name"], set()).add(package.get("version"))
    problems = []
    for name in STACK:
        try:
            have = version(name)
        except importlib.metadata.PackageNotFoundError:
            have = None
        if have not in pinned.get(name, set()):
            problems.append(f"{name} {have or 'not installed'}; the lock pins {' or '.join(sorted(pinned.get(name, ['nothing'])))}")
    return problems


def pool_rows(ba, policy, item, rows, scratch):
    """pool_split of the build over rows, into a scratch pool and index; its report entry."""
    target = Path(tempfile.mkdtemp(dir=scratch)) / "split.jsonl"
    database = sqlite3.connect(":memory:")
    database.execute(ba.TABLE)
    try:
        return ba.pool_split(item["dataset"], item["revision"], item["configuration"], item["split"], iter(rows),
                             item["license"], ba.ASSETS / "notices" / item["dataset"].split("/", 1)[1],
                             ba.Screens(policy), ba.Generators(policy), target, database, {"benchmark_repo_rows": {}})
    finally:
        database.close()
        shutil.rmtree(target.parent, ignore_errors=True)


def check_json(ba, hub, item, policy, scratch):
    """The first batch of a JSON lines file through the build's reader and pool_split."""
    builder, file = item["builder"], item["file"]
    with hub.open_file(builder, file) as stream:
        batch = next(ba.json_lines_batches(stream, builder.config.chunksize), b"")
    rows, typed = ba.json_batch_rows(batch, file)
    if not rows:
        raise RuntimeError("the first batch has no rows")
    entry = pool_rows(ba, policy, item, rows, scratch)
    return {"bytes": len(batch), "rows": len(rows), "typing": "pyarrow" if typed else "as parsed",
            "kept": entry["kept"], "dropped": entry["dropped"], "status_of_split": entry["status"]}


def check_parquet(ba, hub, item, policy, scratch):
    """The footer and schema of a parquet file, read as the datasets parquet loader reads them first."""
    import pyarrow.dataset as ds
    from datasets import Features
    builder, file = item["builder"], item["file"]
    with hub.open_file(builder, file) as stream:
        fragment = ds.ParquetFileFormat().make_fragment(stream)
        groups = fragment.row_groups
        schema = fragment.physical_schema
    Features.from_arrow_schema(schema)
    if not groups:
        raise RuntimeError("the file has no row groups")
    return {"row_groups": len(groups), "rows": sum(group.num_rows for group in groups), "columns": len(schema)}


CHECKS = {"json": check_json, "parquet": check_parquet}


def describe(result):
    if "typing" in result:
        return (f"first batch {result['bytes']} bytes, {result['rows']} rows, {result['typing']}, "
                f"{result['kept']} kept by the screens ({result['status_of_split']} split)")
    return f"footer: {result['row_groups']} row groups, {result['rows']} rows, {result['columns']} columns"


def plan(ba, hub, sources, cache, only=()):
    """The files the build reads, in its order, and the failures of listing them.

    Returns (items, failures): items are dicts with dataset, configuration,
    split, kind, builder and file; failures are dicts with dataset,
    configuration and error."""
    items, failures = [], []
    for short, revision in sources["datasets"].items():
        if only and short not in only:
            continue
        dataset = "nvidia/" + short
        try:
            license_name = hub.card_license(dataset, revision)
            configurations = hub.config_names(dataset, revision, cache)
            if not configurations:
                raise RuntimeError("no configurations")
        except Exception as error:  # noqa: BLE001 (reported per dataset)
            failures.append({"dataset": dataset, "configuration": None, "error": f"{type(error).__name__}: {error}"})
            continue
        for configuration in configurations:
            try:
                builder = hub.builder(dataset, configuration, revision, cache)
                kind = "json" if ba.json_lines_builder(builder) else builder.name
                if kind not in CHECKS:
                    raise RuntimeError(f"no preflight check for the {kind} loader")
                for split, files in hub.split_files(builder):
                    if not files:
                        raise RuntimeError(f"split {split} has no files")
                    items += [{"dataset": dataset, "revision": revision, "license": license_name,
                               "configuration": configuration, "split": split, "kind": kind, "builder": builder,
                               "file": file} for file in files]
            except Exception as error:  # noqa: BLE001 (reported per configuration)
                failures.append({"dataset": dataset, "configuration": configuration,
                                 "error": f"{type(error).__name__}: {error}"})
    return items, failures


def check(ba, hub, item, checks, policy, scratch):
    started = time.monotonic()
    try:
        result = checks[item["kind"]](ba, hub, item, policy, scratch)
        result["status"] = "PASS"
    except Exception as error:  # noqa: BLE001 (one FAIL line per file)
        result = {"status": "FAIL", "error": f"{type(error).__name__}: {str(error)[:300]}"}
    result["seconds"] = round(time.monotonic() - started, 2)
    return result


def run(ba, hub, sources, policy, *, jobs=JOBS, only=(), checks=None, out=print):
    """Check every file; returns the report (status PASS or FAIL)."""
    started = time.monotonic()
    scratch = Path(tempfile.mkdtemp(prefix="d153-preflight-"))
    cache = scratch / "hf-datasets"
    cache.mkdir()
    try:
        items, failures = plan(ba, hub, sources, cache, only)
        with concurrent.futures.ThreadPoolExecutor(max(1, jobs)) as pool:
            results = list(pool.map(lambda item: check(ba, hub, item, checks or CHECKS, policy, scratch), items))
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    report = {"format": 1, "datasets": {}, "failures": failures}
    for failure in failures:
        where = failure["dataset"] + ("" if failure["configuration"] is None else " " + failure["configuration"])
        out(f"FAIL {where}: {failure['error']}")
    for item, result in zip(items, results):
        entry = report["datasets"].setdefault(item["dataset"], {"revision": item["revision"], "license": item["license"],
                                                                "files": []})
        name = str(item["file"]).rsplit("@", 1)[-1]
        entry["files"].append({"configuration": item["configuration"], "split": item["split"], "kind": item["kind"],
                               "file": name, **result})
        what = describe(result) if result["status"] == "PASS" else result["error"]
        out(f"{result['status']} {item['dataset']} {item['configuration']}/{item['split']} {name} "
            f"({item['kind']}, {result['seconds']} s): {what}")
    failed = failures or any(r["status"] != "PASS" for r in results)
    for dataset, entry in report["datasets"].items():
        bad = sum(f["status"] != "PASS" for f in entry["files"])
        out(f"{'FAIL' if bad else 'PASS'} {dataset}: {len(entry['files'])} files, {bad} failed, license {entry['license']}")
    report["status"] = "FAIL" if failed else "PASS"
    report["files"] = len(items)
    report["seconds"] = round(time.monotonic() - started, 1)
    out(f"{report['status']}: {len(items)} files of {len(report['datasets'])} datasets in {report['seconds']} s")
    return report


def main(argv=None, *, hub=None, version=importlib.metadata.version, checks=None, out=print) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--sources", type=Path, default=ENV / "sources.json")
    parser.add_argument("--policy", type=Path, default=ENV / "data-policy.json")
    parser.add_argument("--build-assets", type=Path, default=ENV / "tools" / "build_assets.py")
    parser.add_argument("--lock", type=Path, default=LOCK)
    parser.add_argument("--dataset", action="append", default=[], help="a short dataset name of sources.json")
    parser.add_argument("--jobs", type=int, default=JOBS)
    parser.add_argument("--json", type=Path, help="write the report here")
    args = parser.parse_args(argv)
    problems = stack_problems(args.lock, version)
    if problems:
        out("FAIL the data venv stack differs from the lock: " + "; ".join(problems))
        return 2
    ba = load_build_assets(args.build_assets)
    sources = json.loads(args.sources.read_text())
    try:
        policy = ba.load_policy(args.policy)
        ba.check_baked(sources, policy)
    except RuntimeError as error:
        out(f"FAIL {error}")
        return 2
    unknown = sorted(set(args.dataset) - set(sources["datasets"]))
    if unknown:
        out("FAIL not a baked dataset of sources.json: " + ", ".join(unknown))
        return 2
    report = run(ba, hub or ba.HfHub(), sources, policy, jobs=args.jobs, only=tuple(args.dataset), checks=checks, out=out)
    report["stack"] = {name: version(name) for name in STACK}
    if args.json:
        args.json.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
    return 0 if report["status"] == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())
