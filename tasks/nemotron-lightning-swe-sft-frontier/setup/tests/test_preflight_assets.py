"""Tests of setup/preflight_assets.py, the preflight of the baked data pool.

Run from the task root: ``python -m pytest setup/tests/test_preflight_assets.py``.

Everything runs offline with a fake Hub (HfHub with its datasets calls
replaced, the files in memory); the parquet footer check, which needs
pyarrow, is replaced by a stand in. The real run is the operator's, with the
data venv stack and the Hub.
"""

from __future__ import annotations

import importlib.util
import io
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.dont_write_bytecode = True


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


preflight = _load("d153_preflight_assets", ROOT / "setup" / "preflight_assets.py")
ba = preflight.load_build_assets()
SOURCES = json.loads((ROOT / "environment" / "sources.json").read_text())
POLICY = ba.load_policy(ROOT / "environment" / "data-policy.json")
LOCK_VERSIONS = {"datasets": "4.0.0", "pyarrow": "19.0.1", "pandas": "2.3.3", "huggingface-hub": "0.36.2",
                 "fsspec": "2025.3.0"}


def jsonl(rows):
    return b"".join(json.dumps(row).encode() + b"\n" for row in rows)


def default_file():
    return jsonl([{"n": i, "text": "row %d" % i} for i in range(40)])


def pivot_row(i):
    return {"responses_create_params": {"input": [
        {"role": "user", "content": f"Fix issue {i} of the widget parser."},
        {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Running the tests."}]}]},
        "metadata": {"instance_id": f"acme__widgets-{i}"}}


class Builder:
    def __init__(self, name, chunksize=256):
        self.name, self.repo_id = name, "nvidia/x"
        self.config = type("Config", (), {"chunksize": chunksize, "features": None, "field": None,
                                          "encoding": "utf-8", "data_dir": None})()
        self.info = type("Info", (), {"features": None})()


class Counted(io.BytesIO):
    """A stream that records how many bytes were read."""

    def __init__(self, data, log):
        super().__init__(data)
        self.log = log

    def read(self, size=-1):
        out = super().read(size)
        self.log.append(len(out))
        return out

    def readline(self, size=-1):
        out = super().readline(size)
        self.log.append(len(out))
        return out


class FakeHub(ba.HfHub):
    """The eight baked datasets: one configuration each (two for
    Open-SWE-Traces), JSON lines or parquet files in memory."""

    def __init__(self, files=None, kinds=None, broken=()):
        self.files = files or {}
        self.kinds = kinds or {}
        self.broken = set(broken)
        self.reads = {}

    def card_license(self, dataset, revision):
        if dataset in self.broken:
            raise OSError("401 Client Error for the dataset card")
        return "cc-by-4.0"

    def config_names(self, dataset, revision, cache):
        assert cache.name == "hf-datasets" and cache.is_dir()
        return ["v1.0", "v1.1"] if dataset.endswith("Open-SWE-Traces") else ["default"]

    def builder(self, dataset, configuration, revision, cache):
        builder = Builder(self.kinds.get(dataset, "json"))
        builder.dataset, builder.configuration = dataset, configuration
        return builder

    def split_files(self, builder):
        short = builder.dataset.split("/")[1]
        suffix = ".jsonl" if builder.name == "json" else ".parquet"
        return [("train", [f"hf://datasets/{builder.dataset}@rev/{builder.configuration}/{short}-{n}{suffix}"
                           for n in range(2)])]

    def open_file(self, builder, file):
        name = file.rsplit("/", 1)[1]
        log = self.reads.setdefault(name, [])
        return Counted(self.files.get(name, default_file()), log)


def fake_parquet(ba_module, hub, item, policy, scratch):
    with hub.open_file(item["builder"], item["file"]):
        pass
    return {"row_groups": 1, "rows": 2500, "columns": 9}


CHECKS = {"json": preflight.check_json, "parquet": fake_parquet}
PARQUET = {"nvidia/Nemotron-SFT-SWE-v3": "parquet", "nvidia/SWE-Zero-openhands-trajectories": "parquet",
           "nvidia/Open-SWE-Traces": "parquet"}


def run_main(argv, hub, versions=LOCK_VERSIONS):
    lines = []
    code = preflight.main(argv, hub=hub, version=lambda name: versions[name], checks=CHECKS, out=lines.append)
    return code, lines


def test_every_pinned_file_passes_and_only_the_first_batch_is_read(tmp_path):
    files = {"Nemotron-RL-Agentic-SWE-Pivot-v1-0.jsonl": jsonl([pivot_row(i) for i in range(30)])}
    hub = FakeHub(files, PARQUET)
    code, lines = run_main(["--json", str(tmp_path / "report.json"), "--jobs", "4"], hub)
    assert code == 0, lines
    report = json.loads((tmp_path / "report.json").read_text())
    assert report["status"] == "PASS" and sorted(report["datasets"]) == sorted("nvidia/" + s for s in SOURCES["datasets"])
    summaries = [line.split(":")[0].split()[1] for line in lines if line.startswith("PASS nvidia/") and " files, " in line]
    assert summaries == ["nvidia/" + s for s in SOURCES["datasets"]]  # in the build order of sources.json
    assert report["files"] == 18 and report["stack"] == LOCK_VERSIONS
    pivot = report["datasets"]["nvidia/Nemotron-RL-Agentic-SWE-Pivot-v1"]["files"][0]
    assert pivot["typing"] == "as parsed" and pivot["kept"] == pivot["rows"] and pivot["status"] == "PASS"
    typed = report["datasets"]["nvidia/Nemotron-SWE-v1"]["files"][0]
    assert typed["typing"] == "pyarrow" and typed["file"].endswith("Nemotron-SWE-v1-0.jsonl")
    traces = report["datasets"]["nvidia/Open-SWE-Traces"]["files"]
    assert len(traces) == 4 and all(f["kind"] == "parquet" and f["rows"] == 2500 for f in traces)
    # one batch: a read of chunksize bytes and the rest of that line, never the whole file
    for name, log in hub.reads.items():
        if name.endswith(".jsonl"):
            assert len(log) == 2 and log[0] == 256 and sum(log) < len(files.get(name, default_file())), name
    assert lines[-1].startswith("PASS: 18 files of 8 datasets in ")
    assert any(line.startswith("PASS nvidia/Nemotron-RL-Agentic-SWE-Pivot-v1 default/train ") and "as parsed" in line
               for line in lines)


def test_a_file_that_is_not_json_lines_fails_with_its_name_and_line():
    bad = jsonl([{"n": 1}]) + b"<html>rate limited</html>\n"
    hub = FakeHub({"Nemotron-SFT-SWE-v2-1.jsonl": bad}, PARQUET)
    code, lines = run_main(["--dataset", "Nemotron-SFT-SWE-v2"], hub)
    assert code == 1
    fail = [line for line in lines if line.startswith("FAIL nvidia/Nemotron-SFT-SWE-v2 default/train")]
    assert len(fail) == 1 and "Nemotron-SFT-SWE-v2-1.jsonl" in fail[0]
    assert "JsonLinesError" in fail[0] and "line 2: not a JSON value" in fail[0]
    assert "FAIL nvidia/Nemotron-SFT-SWE-v2: 2 files, 1 failed, license cc-by-4.0" in lines
    assert lines[-1].startswith("FAIL: 2 files of 1 datasets")


def test_an_empty_first_batch_and_a_card_failure_fail():
    hub = FakeHub({"Nemotron-SWE-v1-0.jsonl": b"\n\n"}, PARQUET, broken={"nvidia/Nemotron-Cascade-SFT-SWE"})
    code, lines = run_main([], hub)
    assert code == 1
    assert any("Nemotron-SWE-v1-0.jsonl" in line and "the first batch has no rows" in line for line in lines)
    assert "FAIL nvidia/Nemotron-Cascade-SFT-SWE: OSError: 401 Client Error for the dataset card" in lines


def test_an_unknown_loader_or_a_json_schema_fails_its_configuration():
    hub = FakeHub({}, {**PARQUET, "nvidia/Nemotron-SWE-v1": "csv"})
    code, lines = run_main(["--dataset", "Nemotron-SWE-v1", "--dataset", "Nemotron-SFT-SWE-v3"], hub)
    assert code == 1 and "FAIL nvidia/Nemotron-SWE-v1 default: RuntimeError: no preflight check for the csv loader" in lines

    class SchemaHub(FakeHub):
        def builder(self, dataset, configuration, revision, cache):
            builder = super().builder(dataset, configuration, revision, cache)
            builder.info.features = {"text": "string"}
            return builder

    code, lines = run_main(["--dataset", "Nemotron-SWE-v1"], SchemaHub())
    assert code == 1 and any("schema, a field or a non UTF-8" in line for line in lines)


def test_the_stack_must_be_the_lock_pins():
    code, lines = run_main([], FakeHub(), {**LOCK_VERSIONS, "pyarrow": "25.0.0"})
    assert code == 2 and lines == ["FAIL the data venv stack differs from the lock: pyarrow 25.0.0; the lock pins 19.0.1"]
    assert preflight.stack_problems(version=lambda name: LOCK_VERSIONS[name]) == []
    lock = (ROOT / "environment" / "locks" / "nemotron-uv.lock").read_text()
    for name, version in LOCK_VERSIONS.items():
        assert f'name = "{name}"\nversion = "{version}"' in lock


def test_inputs_must_agree(tmp_path):
    sources = dict(SOURCES, datasets=dict(SOURCES["datasets"], **{"Nemotron-SWE-v1": "f" * 40}))
    (tmp_path / "sources.json").write_text(json.dumps(sources))
    code, lines = run_main(["--sources", str(tmp_path / "sources.json")], FakeHub())
    assert code == 2 and lines == ["FAIL data-policy.json and sources.json disagree on the baked datasets."]
    code, lines = run_main(["--dataset", "Nemotron-SWE-v9"], FakeHub())
    assert code == 2 and lines == ["FAIL not a baked dataset of sources.json: Nemotron-SWE-v9"]


def test_the_json_check_is_the_build_reader(monkeypatch, tmp_path):
    """check_json reads with build_assets' own batch functions, so the
    preflight fails where the build would."""
    calls = []
    real = ba.json_batch_rows
    monkeypatch.setattr(ba, "json_batch_rows", lambda batch, where="", first_line=1: calls.append(where) or real(batch, where))
    hub = FakeHub()
    item = {"dataset": "nvidia/Nemotron-SWE-v1", "revision": SOURCES["datasets"]["Nemotron-SWE-v1"], "license": "cc-by-4.0",
            "configuration": "default", "split": "r2e_gym", "kind": "json", "builder": Builder("json"),
            "file": "hf://datasets/nvidia/Nemotron-SWE-v1@rev/data/r2e_gym.jsonl"}
    hub.files["r2e_gym.jsonl"] = jsonl([{"repo": "django/django", "text": "x"}, {"repo": "acme/widgets", "text": "y"}])
    result = preflight.check_json(ba, hub, item, POLICY, tmp_path)
    assert calls == [item["file"]] and result["rows"] == 2 and result["kept"] == 1
    assert result["dropped"] == {"repo:django/django": 1, "repo_attribution": 1}


def test_parquet_footer_check_reads_through_the_build_open(monkeypatch):
    pytest.importorskip("pyarrow")
    pytest.importorskip("datasets")
    import pyarrow as pa
    import pyarrow.parquet as pq
    sink = io.BytesIO()
    pq.write_table(pa.table({"messages": [[{"role": "user", "content": "x"}]] * 3, "repo": ["a/b"] * 3}), sink)
    hub = FakeHub({"Nemotron-SFT-SWE-v3-0.parquet": sink.getvalue()})
    item = {"builder": Builder("parquet"), "file": "hf://datasets/nvidia/Nemotron-SFT-SWE-v3@rev/default/Nemotron-SFT-SWE-v3-0.parquet"}
    assert preflight.check_parquet(ba, hub, item, POLICY, None) == {"row_groups": 1, "rows": 3, "columns": 2}
    hub.files["Nemotron-SFT-SWE-v3-0.parquet"] = b"PAR1 not a parquet file"
    with pytest.raises(Exception):
        preflight.check_parquet(ba, hub, item, POLICY, None)
