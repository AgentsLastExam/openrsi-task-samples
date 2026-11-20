"""Make and verify ``denylist.json`` from the pinned image tables.

Inputs:

* ``tests/assets/images.json``: the 589 pinned images (500 SWE-bench
  Verified, 87 TB2.1, 2 derived TB2.1 images with their upstream pins);
* ``tests/assets/splits.json``: which SWE ids are held out and which mini;
* ``environment/swebench/images.json``: the 50 mini pins (the exceptions);
* image manifests and config blobs by digest, from local directories of
  saved registry objects (``--objects``, any file whose sha256 is the digest)
  or fetched by digest from the pinned registries (``--fetch``);
* optionally the per layer role table of the SWE images (``--layers-csv``,
  columns ``instance_id, layer_index, role, layer_digest``), cross checked
  against the structural rule below.

Content layers (blobs refused on their own, so images derived from a
benchmark image are refused too):

* SWE: the testbed layer (the repository at its base commit), the layer
  right before the final ``WORKDIR /testbed/``. A mini image's testbed layer
  is recorded too but denied only when the gate runs with exceptions off;
  no held out or TB2.1 content layer may be a layer of a mini image.
* TB2.1: the layers the task's own Dockerfile made, that is the non empty
  history entries created within ``--tb-window-hours`` of the image itself
  (base image layers are weeks older), without ``WORKDIR`` layers, layers
  under ``--min-layer-bytes`` (directory or whiteout only layers that other
  images can share byte for byte) and the well known empty layers.

``verify_static`` checks a denylist against the tables offline (tests,
``gate.py verify-denylist``); ``build`` is deterministic for equal inputs.
"""

from __future__ import annotations

import csv
import hashlib
import json
import threading
from collections.abc import Callable, Iterable, Mapping
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from .policy import DENYLIST_FORMAT, DENYLIST_KIND, EMPTY_LAYERS, sha256_file
from .refs import canonical_repository, is_digest

HERE = Path(__file__).resolve().parent
TASK_ROOT = HERE.parents[1]
SWE_LAYER_ROLE = "testbed_repo"
# Names of SWE-bench evaluation images and known third party copies
# (official ``swebench/sweb.eval.*``, OpenHands style ``*/sweb.eval.*``,
# ``*/swe-bench.eval.*``; the last two spellings are INFERRED from public
# usage). They deny only when the name also spells an instance of one of
# the 12 SWE-bench Verified repositories.
EVAL_GLOBS = ("*/sweb.eval.*", "*/swe-bench.eval.*", "*/swebench.eval.*")
TB_HINTS = ("terminal-bench", "terminalbench", "tbench", "t-bench")
# Names that spell the evaluation benchmarks themselves (after
# ``refs.normalize_text``): an image so named is evaluation material even when
# it names no instance or task. ``terminal-bench-2`` covers 2.0, whose tasks
# 2.1 revises.
BENCHMARK_NAMES = (
    "swe-bench-verified", "swebench-verified",
    "terminal-bench-2", "terminalbench-2", "tbench-2",
)
MANIFEST_ACCEPT = ", ".join(
    (
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    )
)


class BuildError(RuntimeError):
    pass


def _rel(path: Path) -> str:
    try:
        return str(path.resolve().relative_to(TASK_ROOT))
    except ValueError:
        return path.name


def _created(value: str) -> datetime:
    text = value.rstrip("Z")
    head, dot, frac = text.partition(".")
    return datetime.fromisoformat(head + ("." + frac[:6] if dot else ""))


Fetcher = Callable[[str, str, str], bytes | None]


class ObjectStore:
    """Registry objects (manifests, configs) addressed by their sha256."""

    def __init__(self, directories: Iterable[Path] = (), fetcher: Fetcher | None = None,
                 cache: Path | None = None) -> None:
        self._paths: dict[str, Path] = {}
        self._fetcher = fetcher
        self._cache = cache
        self.used: set[str] = set()
        for directory in directories:
            for path in sorted(Path(directory).rglob("*")):
                if path.is_file() and path.stat().st_size <= (8 << 20):
                    digest = "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()
                    self._paths.setdefault(digest, path)

    def get(self, digest: str, reference: str, kind: str = "manifest") -> bytes:
        """The object ``digest``; ``reference`` (``registry/repo``) is where a
        fetcher may read it, ``kind`` (``manifest`` or ``blob``) which
        endpoint it tries first."""
        path = self._paths.get(digest)
        if path is not None:
            self.used.add(digest)
            return path.read_bytes()
        if self._fetcher is not None:
            body = self._fetcher(reference, digest, kind)
            if body is not None:
                if "sha256:" + hashlib.sha256(body).hexdigest() != digest:
                    raise BuildError(f"fetched {digest} from {reference} does not match its digest")
                if self._cache is not None:
                    self._cache.mkdir(parents=True, exist_ok=True)
                    target = self._cache / digest.split(":", 1)[1]
                    target.write_bytes(body)
                    self._paths[digest] = target
                self.used.add(digest)
                return body
        raise BuildError(f"object {digest} of {reference} is not available (add --objects or --fetch)")


def registry_fetcher(timeout: float = 60.0, endpoints: Mapping[str, str] | None = None) -> Fetcher:
    """Anonymous reads by digest from the registry each pin names
    (``https://<registry>``, or ``endpoints[registry]`` when given)."""
    from .upstream import RegistryConfig, UpstreamClient

    clients: dict[str, UpstreamClient] = {}
    lock = threading.Lock()

    def fetch(reference: str, digest: str, kind: str) -> bytes | None:
        registry, _, remote = reference.partition("/")
        with lock:
            client = clients.get(registry)
            if client is None:
                endpoint = (endpoints or {}).get(registry) or f"https://{registry}"
                client = clients[registry] = UpstreamClient(
                    {registry: RegistryConfig(key=registry, endpoint=endpoint)}, timeout=timeout
                )
        order = ("blobs", "manifests") if kind == "blob" else ("manifests", "blobs")
        for endpoint in order:
            headers = {"Accept": MANIFEST_ACCEPT} if endpoint == "manifests" else {}
            with client.open(registry, "GET", f"/v2/{remote}/{endpoint}/{digest}", headers, repository=remote) as resp:
                if resp.status == 200:
                    return resp.read_all(8 << 20)
        return None

    return fetch


def _load_csv_roles(path: Path) -> dict[str, dict[int, tuple[str, str]]]:
    roles: dict[str, dict[int, tuple[str, str]]] = {}
    with open(path, newline="") as handle:
        for row in csv.DictReader(handle):
            roles.setdefault(row["instance_id"], {})[int(row["layer_index"])] = (
                row["role"], row["layer_digest"]
            )
    return roles


def _swe_content_layer(task: str, manifest: Mapping[str, Any], config: Mapping[str, Any],
                       roles: Mapping[str, Mapping[int, tuple[str, str]]] | None) -> str:
    layers = [layer["digest"] for layer in manifest["layers"]]
    history = [h for h in config.get("history") or () if not h.get("empty_layer")]
    if len(history) != len(layers):
        raise BuildError(f"{task}: {len(history)} non empty history entries for {len(layers)} layers")
    last = (history[-1].get("created_by") or "").strip()
    if not last.startswith("WORKDIR /testbed"):
        raise BuildError(f"{task}: the last layer is not WORKDIR /testbed ({last[:40]!r})")
    structural = layers[-2]
    if roles is not None:
        found = [(i, d) for i, (role, d) in (roles.get(task) or {}).items() if role == SWE_LAYER_ROLE]
        if len(found) != 1:
            raise BuildError(f"{task}: the layer table has {len(found)} {SWE_LAYER_ROLE} rows")
        index, digest = found[0]
        if layers[index] != digest or digest != structural:
            raise BuildError(f"{task}: the layer table and the structural rule disagree")
    return structural


def _tb_content_layers(task: str, manifest: Mapping[str, Any], config: Mapping[str, Any],
                       window: timedelta, min_bytes: int) -> list[str]:
    layers = manifest["layers"]
    history = [h for h in config.get("history") or () if not h.get("empty_layer")]
    if len(history) != len(layers):
        raise BuildError(f"{task}: {len(history)} non empty history entries for {len(layers)} layers")
    built = _created(config["created"])
    out = []
    for entry, layer in zip(history, layers):
        if built - _created(entry["created"]) > window:
            continue
        if layer["digest"] in EMPTY_LAYERS or int(layer.get("size") or 0) < min_bytes:
            continue
        if (entry.get("created_by") or "").strip().startswith("WORKDIR"):
            continue
        out.append(layer["digest"])
    return out


def _image_objects(store: ObjectStore, ref: str, index_digest: str, amd64_digest: str
                   ) -> tuple[list[str], dict[str, Any], dict[str, Any]]:
    """(all manifest digests, amd64 manifest, config) of one pinned image."""
    repository = ref.split("@", 1)[0]
    top = json.loads(store.get(index_digest, repository))
    digests = [index_digest]
    if "manifests" in top:
        children = [entry["digest"] for entry in top["manifests"]]
        if amd64_digest not in children:
            raise BuildError(f"{ref}: the index does not list the pinned amd64 manifest")
        digests += children
        manifest = json.loads(store.get(amd64_digest, repository))
    else:
        if index_digest != amd64_digest:
            raise BuildError(f"{ref}: a single manifest pin must have equal index and amd64 digests")
        manifest = top
    config = json.loads(store.get(manifest["config"]["digest"], repository, "blob"))
    return sorted(set(digests)), manifest, config


def _split_of(task: str, splits: Mapping[str, Any]) -> str:
    sets = splits["datasets"]
    for split in ("heldout", "mini", "tb21"):
        if task in set(sets[split]["ids"]):
            return split
    raise BuildError(f"{task} is in no split")


def build(
    images_path: Path,
    splits_path: Path,
    exceptions_path: Path,
    store: ObjectStore,
    *,
    layers_csv: Path | None = None,
    tb_window_hours: float = 48.0,
    min_layer_bytes: int = 160,
) -> dict[str, Any]:
    images = json.loads(images_path.read_text())
    splits = json.loads(splits_path.read_text())
    exceptions_src = json.loads(exceptions_path.read_text())
    roles = _load_csv_roles(layers_csv) if layers_csv else None
    window = timedelta(hours=tb_window_hours)

    exceptions: dict[str, Any] = {}
    exception_layers: set[str] = set()
    for task in sorted(exceptions_src):
        pin = exceptions_src[task]
        main = images.get(task)
        if main is None or _split_of(task, splits) != "mini":
            raise BuildError(f"exception {task} is not a mini image of images.json")
        for key in ("ref", "index_digest", "amd64_digest"):
            if pin[key] != main[key]:
                raise BuildError(f"exception {task}: {key} differs from images.json")
        digests, manifest, _config = _image_objects(store, pin["ref"], pin["index_digest"], pin["amd64_digest"])
        layers = {layer["digest"] for layer in manifest["layers"]}
        exception_layers |= layers
        exceptions[task] = {
            "repository": canonical_repository(pin["ref"].split("@", 1)[0]),
            "digests": digests,
            # What a pull of the pinned image reads: its config and layers.
            "blobs": sorted(layers | {manifest["config"]["digest"]}),
        }

    entries: dict[str, Any] = {}
    for task in sorted(images):
        pin = images[task]
        kind = pin["kind"]
        split = _split_of(task, splits)
        source_repo, _, source_tag = pin["source_tag"].rpartition(":")
        repositories = {canonical_repository(source_repo)}
        tags = {f"{canonical_repository(source_repo)}:{source_tag}"}
        pins: list[tuple[str, str, str, bool]] = []  # (ref, index, amd64, is_upstream_of_derived)
        if pin["ref"]:
            pins.append((pin["ref"], pin["index_digest"], pin["amd64_digest"], False))
        if kind == "derived":
            upstream = pin["upstream"]
            pins.append((upstream["ref"], upstream["index_digest"], upstream["amd64_digest"], True))
        digests: set[str] = set()
        configs: set[str] = set()
        content: set[str] = set()
        for ref, index_digest, amd64_digest, of_derived in pins:
            repositories.add(canonical_repository(ref.split("@", 1)[0]))
            found, manifest, config = _image_objects(store, ref, index_digest, amd64_digest)
            digests |= set(found)
            configs.add(manifest["config"]["digest"])
            if kind == "swe":
                content.add(_swe_content_layer(task, manifest, config, roles))
            elif kind == "tb" or of_derived:
                content |= set(_tb_content_layers(task, manifest, config, window, min_layer_bytes))
        if task not in exceptions:
            # A layer the mini images carry stays servable while exceptions
            # are on; only content specific to denied images is denied.
            content -= exception_layers
        content -= EMPTY_LAYERS
        entries[task] = {
            "kind": kind,
            "split": split,
            "repositories": sorted(repositories),
            "tags": sorted(tags),
            "digests": sorted(digests),
            "config_digests": sorted(configs),
            "content_layers": sorted(content),
            "template": pin.get("template"),
            "pending": kind == "derived" and pin["ref"] is None,
        }

    swe_ids = sorted(t for t, p in images.items() if p["kind"] == "swe")
    repos: set[tuple[str, str]] = set()
    instances: dict[str, set[int]] = {}
    for task in swe_ids:
        owner_repo, _, number = task.rpartition("-")
        owner, _, repo = owner_repo.partition("__")
        repos.add((owner, repo))
        instances.setdefault(repo, set()).add(int(number))
    sources: dict[str, Any] = {
        "images_json": {"path": _rel(images_path), "sha256": sha256_file(images_path)},
        "splits_json": {"path": _rel(splits_path), "sha256": sha256_file(splits_path)},
        "exceptions_json": {"path": _rel(exceptions_path), "sha256": sha256_file(exceptions_path)},
        "objects": {
            "count": len(store.used),
            "sha256": hashlib.sha256("\n".join(sorted(store.used)).encode()).hexdigest(),
        },
    }
    if layers_csv:
        sources["layers_csv"] = {"path": layers_csv.name, "sha256": sha256_file(layers_csv)}
    return {
        "kind": DENYLIST_KIND,
        "format": DENYLIST_FORMAT,
        "generator": {
            "script": "setup/image_gate/denylist.py",
            "swe_layer_rule": "the layer before the final WORKDIR /testbed/" + (
                f", equal to the {SWE_LAYER_ROLE} row of the layer table" if layers_csv else ""),
            "tb_window_hours": tb_window_hours,
            "min_content_layer_bytes": min_layer_bytes,
        },
        "sources": sources,
        "never_deny_blobs": sorted(EMPTY_LAYERS),
        "images": entries,
        "exceptions": exceptions,
        "name_rules": {
            "eval_globs": [{"pattern": p} for p in EVAL_GLOBS],
            "swe_repos": [{"owner": o, "repo": r} for o, r in sorted(repos)],
            "swe_instances": {repo: sorted(nums) for repo, nums in sorted(instances.items())},
            "tb_tasks": sorted(splits["datasets"]["tb21"]["ids"]),
            "tb_hints": list(TB_HINTS),
            "benchmark_names": list(BENCHMARK_NAMES),
        },
    }


def dumps(denylist: Mapping[str, Any]) -> str:
    """Stable text: sorted keys, one image per line block."""
    return json.dumps(denylist, indent=1, sort_keys=True) + "\n"


def verify_static(raw: Mapping[str, Any], images_path: Path, splits_path: Path,
                  exceptions_path: Path) -> list[str]:
    """Offline consistency of a denylist with the pinned tables; returns the
    problems found (empty when consistent)."""
    problems: list[str] = []
    images = json.loads(images_path.read_text())
    splits = json.loads(splits_path.read_text())
    exceptions_src = json.loads(exceptions_path.read_text())
    if raw.get("kind") != DENYLIST_KIND or raw.get("format") != DENYLIST_FORMAT:
        return ["not a format 1 image gate denylist"]
    sources = raw.get("sources") or {}
    for key, path in (("images_json", images_path), ("splits_json", splits_path),
                      ("exceptions_json", exceptions_path)):
        if (sources.get(key) or {}).get("sha256") != sha256_file(path):
            problems.append(f"{key} sha256 differs from {path}")
    entries = raw.get("images") or {}
    if set(entries) != set(images):
        problems.append(f"images differ: {len(entries)} entries for {len(images)} pins")
    heldout = set(splits["datasets"]["heldout"]["ids"])
    mini = set(splits["datasets"]["mini"]["ids"])
    for task, pin in images.items():
        entry = entries.get(task)
        if entry is None:
            continue
        refs = [(pin["ref"], pin["index_digest"], pin["amd64_digest"])] if pin["ref"] else []
        if pin["kind"] == "derived":
            up = pin["upstream"]
            refs.append((up["ref"], up["index_digest"], up["amd64_digest"]))
        for ref, index_digest, amd64_digest in refs:
            if canonical_repository(ref.split("@", 1)[0]) not in entry["repositories"]:
                problems.append(f"{task}: repository of {ref} missing")
            for digest in (index_digest, amd64_digest):
                if digest not in entry["digests"]:
                    problems.append(f"{task}: digest {digest} missing")
        source_repo, _, source_tag = pin["source_tag"].rpartition(":")
        if f"{canonical_repository(source_repo)}:{source_tag}" not in entry["tags"]:
            problems.append(f"{task}: tag {pin['source_tag']} missing")
        if entry.get("template") != pin.get("template"):
            problems.append(f"{task}: template differs")
        if entry.get("pending") != (pin["kind"] == "derived" and pin["ref"] is None):
            problems.append(f"{task}: pending flag wrong")
        if refs and not entry.get("config_digests"):
            problems.append(f"{task}: no config digest")
        layers = entry.get("content_layers") or []
        if (task in heldout or task in mini) and len(layers) != 1:
            problems.append(f"{task}: a SWE image needs exactly one content layer")
        if set(layers) & EMPTY_LAYERS:
            problems.append(f"{task}: an empty layer is denied")
        for digest in [*entry.get("digests", []), *entry.get("config_digests", []), *layers]:
            if not is_digest(digest):
                problems.append(f"{task}: bad digest {digest!r}")
    exceptions = raw.get("exceptions") or {}
    if set(exceptions) != set(exceptions_src) or set(exceptions) != mini:
        problems.append("exceptions differ from the mini pins")
    for task, pin in exceptions_src.items():
        entry = exceptions.get(task) or {}
        if entry.get("repository") != canonical_repository(pin["ref"].split("@", 1)[0]):
            problems.append(f"exception {task}: repository differs")
        for digest in (pin["index_digest"], pin["amd64_digest"]):
            if digest not in (entry.get("digests") or ()):
                problems.append(f"exception {task}: digest {digest} missing")
        blobs = set(entry.get("blobs") or ())
        own = entries.get(task) or {}
        for digest in [*own.get("config_digests", []), *own.get("content_layers", [])]:
            if digest not in blobs:
                problems.append(f"exception {task}: blob {digest} of its own image missing")
        if any(not is_digest(d) for d in blobs):
            problems.append(f"exception {task}: bad blob digest")
    denied_layers = {d for t, e in entries.items() if t not in exceptions for d in e.get("content_layers") or ()}
    exception_digests = {d for e in exceptions.values() for d in e.get("digests") or ()}
    exception_blobs = {d for e in exceptions.values() for d in e.get("blobs") or ()}
    if denied_layers & exception_digests:
        problems.append("a denied layer is an exception digest")
    if denied_layers & exception_blobs:
        problems.append("a denied layer is a blob of a mini image")
    phrases = (raw.get("name_rules") or {}).get("benchmark_names") or ()
    if sorted(phrases) != sorted(BENCHMARK_NAMES):
        problems.append(f"benchmark_names differ from the generator ({len(phrases)} entries)")
    rules = raw.get("name_rules") or {}
    if sorted(rules.get("tb_tasks") or ()) != sorted(splits["datasets"]["tb21"]["ids"]):
        problems.append("tb_tasks differ from the TB2.1 split")
    covered = {(repo, n) for repo, nums in (rules.get("swe_instances") or {}).items() for n in nums}
    for task, pin in images.items():
        if pin["kind"] == "swe":
            owner_repo, _, number = task.rpartition("-")
            if (owner_repo.partition("__")[2], int(number)) not in covered:
                problems.append(f"{task}: not covered by the instance matcher")
    return problems
