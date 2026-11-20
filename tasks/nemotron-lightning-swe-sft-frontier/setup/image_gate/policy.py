"""Deny data and the gate's decisions.

``denylist.json`` (made by ``denylist.py`` from the pinned image tables) holds,
per benchmark image: its repositories and tags, every manifest digest (index,
linux/amd64 and the index's other children), the config digest, and the
content layers that only that benchmark image carries (the SWE-bench
Verified testbed layer, the TB2.1 task layers). Name rules cover copies under
other names: SWE-bench evaluation image naming for the 12 SWE-bench Verified
repositories, any name or tag that spells one of the 500 instance ids, and
TB2.1 task names under Terminal-Bench style names.

A manifest is refused when its name, its requested digest, its resolved
digest, a child digest, its config or one of its layers is denied. A blob is
refused when its repository name is denied or it is a denied config, content
layer or benchmark manifest. The 50 mini images are the only exception: they
are served under their own repository and only by their pinned digests and
the blobs of their pinned linux/amd64 image, because Work's dev proxy runs
them (DESIGN_v3 7.2). Their manifest digests are refused under any other
name, their tags everywhere, and their repository serves no other blob;
their config and testbed layer are not denied blobs while exceptions are on
(an image built on a mini image carries no other benchmark content). With
exceptions off, all 500 are refused, including images built on a mini image.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .refs import Name, RefError, is_digest, normalize_text, parse_reference, split_name

DENYLIST_KIND = "d153-image-gate-denylist"
DENYLIST_FORMAT = 1
# Empty layers shared by countless unrelated images; never denied.
EMPTY_LAYERS = frozenset(
    {
        "sha256:4f4fb700ef54461cfa02571ae0db9a0dc1e0cdb5577484a6d75e68dc38e8acc1",
        "sha256:a3ed95caeb02ffe68cdd9fd84406680ae93d633cb16422d00e8a7c22955b46d4",
    }
)
MODES = ("denylist", "allowlist")


class DenylistError(RuntimeError):
    """The deny data is malformed or does not match the pinned image tables."""


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


@dataclass(frozen=True)
class Decision:
    allowed: bool
    rule: str | None = None
    reason: str | None = None
    task: str | None = None
    exception: bool = False

    def as_log(self) -> dict[str, Any]:
        out: dict[str, Any] = {"decision": "allowed" if self.allowed else "refused"}
        if self.rule:
            out["rule"] = self.rule
        if self.reason:
            out["reason"] = self.reason
        if self.task:
            out["task"] = self.task
        if self.exception:
            out["exception"] = True
        return out


ALLOW = Decision(True)


def refuse(rule: str, reason: str, task: str | None = None) -> Decision:
    return Decision(False, rule, reason, task)


@dataclass
class Denylist:
    """The loaded deny data with lookup tables."""

    raw: Mapping[str, Any]
    sha256: str
    repositories: dict[str, str] = field(default_factory=dict)
    tags: dict[str, str] = field(default_factory=dict)
    digests: dict[str, str] = field(default_factory=dict)
    configs: dict[str, str] = field(default_factory=dict)
    layers: dict[str, str] = field(default_factory=dict)
    exception_digests: dict[str, dict[str, str]] = field(default_factory=dict)
    exception_blobs: dict[str, dict[str, str]] = field(default_factory=dict)
    exception_tasks: set[str] = field(default_factory=set)
    templates: dict[str, str] = field(default_factory=dict)
    eval_globs: tuple[str, ...] = ()
    swe_repo_re: re.Pattern[str] | None = None
    swe_instance_re: re.Pattern[str] | None = None
    swe_instances: dict[tuple[str, int], str] = field(default_factory=dict)
    tb_hints: tuple[str, ...] = ()
    tb_task_re: re.Pattern[str] | None = None
    benchmark_name_re: re.Pattern[str] | None = None

    @classmethod
    def load(cls, path: str | Path) -> Denylist:
        path = Path(path)
        data = path.read_bytes()
        try:
            raw = json.loads(data)
        except ValueError as error:
            raise DenylistError(f"{path}: not JSON: {error}") from None
        return cls.from_raw(raw, hashlib.sha256(data).hexdigest())

    @classmethod
    def from_raw(cls, raw: Mapping[str, Any], sha256: str = "") -> Denylist:
        if raw.get("kind") != DENYLIST_KIND or raw.get("format") != DENYLIST_FORMAT:
            raise DenylistError("not a format 1 image gate denylist")
        self = cls(raw=raw, sha256=sha256)
        never = set(raw.get("never_deny_blobs") or ()) | EMPTY_LAYERS
        images = raw.get("images")
        if not isinstance(images, Mapping) or not images:
            raise DenylistError("denylist has no images")
        exceptions = raw.get("exceptions") or {}
        for task, entry in exceptions.items():
            repo = _canonical(entry["repository"])
            if task not in images:
                raise DenylistError(f"exception {task} is not a denied image")
            if not entry.get("digests") or not entry.get("blobs"):
                raise DenylistError(f"exception {task} lists no digests or no blobs")
            self.exception_tasks.add(task)
            for digest in entry["digests"]:
                _need_digest(task, digest)
                self.exception_digests.setdefault(repo, {})[digest] = task
            for digest in entry["blobs"]:
                _need_digest(task, digest)
                self.exception_blobs.setdefault(repo, {})[digest] = task
        # Denied images first: a digest that a denied image and an exception
        # image share maps to the denied one, so it stays denied.
        for task in sorted(images, key=lambda t: (t in self.exception_tasks, t)):
            entry = images[task]
            for repo in entry.get("repositories") or ():
                self.repositories.setdefault(_canonical(repo), task)
            for tag in entry.get("tags") or ():
                repo, _, value = tag.rpartition(":")
                self.tags.setdefault(f"{_canonical(repo)}:{value}", task)
            for digest in entry.get("digests") or ():
                _need_digest(task, digest)
                self.digests.setdefault(digest, task)
            for digest in entry.get("config_digests") or ():
                _need_digest(task, digest)
                self.configs.setdefault(digest, task)
            for digest in entry.get("content_layers") or ():
                _need_digest(task, digest)
                if digest in never:
                    raise DenylistError(f"{task}: content layer {digest} is a never denied blob")
                self.layers.setdefault(digest, task)
            if entry.get("template"):
                self.templates[entry["template"]] = task
        rules = raw.get("name_rules") or {}
        self.eval_globs = tuple(rule["pattern"] for rule in rules.get("eval_globs") or ())
        pairs = [
            (normalize_text(item["owner"]), normalize_text(item["repo"]))
            for item in rules.get("swe_repos") or ()
        ]
        if pairs:
            alternatives = "|".join(
                f"{re.escape(owner)}-(?:1776-|s-)?{re.escape(repo)}"
                for owner, repo in sorted(pairs, key=lambda p: (-len(p[0] + p[1]), p))
            )
            self.swe_repo_re = re.compile(rf"(?<![a-z0-9])(?:{alternatives})-[0-9]+(?![0-9])")
        instances = rules.get("swe_instances") or {}
        for slug, numbers in instances.items():
            for number in numbers:
                self.swe_instances[(normalize_text(slug), int(number))] = ""
        for task in images:
            owner_repo, sep, number = task.rpartition("-")
            if sep and "__" in owner_repo and number.isdigit():
                key = (normalize_text(owner_repo.split("__", 1)[1]), int(number))
                if key in self.swe_instances:
                    self.swe_instances[key] = task
        if instances:
            slugs = sorted({normalize_text(s) for s in instances}, key=lambda s: (-len(s), s))
            self.swe_instance_re = re.compile(
                rf"(?<![a-z0-9])({'|'.join(map(re.escape, slugs))})-([0-9]+)(?![0-9])"
            )
        self.tb_hints = tuple(normalize_text(h) for h in rules.get("tb_hints") or ())
        names = sorted(
            {normalize_text(n) for n in rules.get("tb_tasks") or ()}, key=lambda s: (-len(s), s)
        )
        if names:
            self.tb_task_re = re.compile(
                rf"(?<![a-z0-9])({'|'.join(map(re.escape, names))})(?![a-z0-9])"
            )
        phrases = sorted(
            {normalize_text(p) for p in rules.get("benchmark_names") or ()}, key=lambda s: (-len(s), s)
        )
        if phrases:
            self.benchmark_name_re = re.compile(
                rf"(?<![a-z0-9])({'|'.join(map(re.escape, phrases))})(?![a-z])"
            )
        return self

    # -- source pins -------------------------------------------------------------------

    def check_sources(self, files: Mapping[str, Path]) -> None:
        """Refuse when a pinned source table changed since generation."""
        sources = self.raw.get("sources") or {}
        for key, path in files.items():
            pinned = (sources.get(key) or {}).get("sha256")
            if not pinned:
                raise DenylistError(f"denylist pins no {key}")
            actual = sha256_file(path)
            if actual != pinned:
                raise DenylistError(
                    f"{path} changed since the denylist was generated "
                    f"({actual[:12]} != {pinned[:12]}); regenerate it with denylist.py"
                )

    # -- matchers ------------------------------------------------------------------------

    def name_rule(self, canonical: str, tag: str | None) -> Decision | None:
        """The first name rule that denies ``canonical[:tag]``, if any."""
        task = self.repositories.get(canonical)
        if task is not None:
            return refuse("repository", "a benchmark image repository", task)
        if tag is not None:
            task = self.tags.get(f"{canonical}:{tag}")
            if task is not None:
                return refuse("tag", "a benchmark image tag", task)
        text = normalize_text(canonical if tag is None else f"{canonical}:{tag}")
        if self.swe_instance_re is not None:
            for match in self.swe_instance_re.finditer(text):
                key = (match.group(1), int(match.group(2)))
                if key in self.swe_instances:
                    return refuse(
                        "swe-instance",
                        "the name spells a SWE-bench Verified instance",
                        self.swe_instances[key] or None,
                    )
        if self.swe_repo_re is not None and any(
            fnmatch.fnmatchcase(canonical, pattern) for pattern in self.eval_globs
        ):
            if self.swe_repo_re.search(normalize_text(canonical)):
                return refuse(
                    "swe-eval-copy",
                    "a SWE-bench evaluation image of a SWE-bench Verified repository",
                )
        if self.tb_task_re is not None and any(hint in text for hint in self.tb_hints):
            match = self.tb_task_re.search(text)
            if match:
                return refuse(
                    "tb-task", "the name spells a Terminal-Bench 2.1 task", match.group(1)
                )
        if self.benchmark_name_re is not None and self.benchmark_name_re.search(text):
            return refuse("benchmark-name", "the name spells one of the held out benchmarks")
        return None


def _canonical(repository: str) -> str:
    try:
        return split_name(repository).canonical
    except RefError as error:
        raise DenylistError(f"bad repository {repository!r}: {error}") from None


def _need_digest(task: str, digest: Any) -> None:
    if not isinstance(digest, str) or not is_digest(digest):
        raise DenylistError(f"{task}: bad digest {digest!r}")


@dataclass
class Policy:
    """Decisions for one gate: deny data, mode, upstreams and exceptions."""

    denylist: Denylist
    registries: frozenset[str]
    mode: str = "denylist"
    allow: tuple[str, ...] = ()
    exceptions: bool = True
    extra_deny_globs: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.mode not in MODES:
            raise ValueError(f"mode must be one of {MODES}")
        if self.mode == "allowlist" and not self.allow:
            raise ValueError("allowlist mode needs at least one allow pattern")

    # -- names -----------------------------------------------------------------------

    def exception_for(self, name: Name, digest: str) -> str | None:
        """The mini task whose pinned manifest ``digest`` is under ``name``."""
        if not self.exceptions:
            return None
        return (self.denylist.exception_digests.get(name.canonical) or {}).get(digest)

    def exception_blob_for(self, name: Name, digest: str) -> str | None:
        """The mini task whose pinned image has blob ``digest`` under ``name``."""
        if not self.exceptions:
            return None
        return (self.denylist.exception_blobs.get(name.canonical) or {}).get(digest)

    def check_name(self, name: Name, reference: str | None, kind: str) -> Decision:
        """Name level decision before any upstream request.

        ``kind`` is ``manifest``, ``blob`` or ``tags``; ``reference`` is the
        tag or digest of a manifest request, the digest of a blob request.
        """
        if name.registry not in self.registries:
            return refuse("registry", f"registry {name.registry} is not served by this gate")
        exception = False
        if kind == "manifest" and reference and is_digest(reference):
            exception = self.exception_for(name, reference) is not None
        elif kind == "blob":
            if reference and is_digest(reference):
                blob = self._blob_rule(reference, name)
                if blob is not None:
                    return blob
                exception = self.exception_blob_for(name, reference) is not None
        if self.mode == "allowlist" and not exception:
            if not any(fnmatch.fnmatchcase(name.canonical, p) for p in self.allow):
                return refuse("allowlist", "the repository is not on the gate's allowlist")
        if exception:
            return Decision(True, exception=True)
        for pattern in self.extra_deny_globs:
            if fnmatch.fnmatchcase(name.canonical, pattern):
                return refuse("operator-glob", f"denied by the operator pattern {pattern}")
        tag = reference if kind == "manifest" and reference and not is_digest(reference) else None
        found = self.denylist.name_rule(name.canonical, tag)
        if found is not None:
            return found
        if kind == "manifest" and reference and is_digest(reference):
            task = self.denylist.digests.get(reference)
            if task is not None:
                return refuse("digest", "a benchmark image digest", task)
        return ALLOW

    # -- content ---------------------------------------------------------------------

    def _served_task(self, task: str | None) -> bool:
        """Configs and layers of an exception image are not denied blobs
        while exceptions are on (the mini images are served)."""
        return task is not None and self.exceptions and task in self.denylist.exception_tasks

    def _blob_rule(self, digest: str, name: Name | None = None) -> Decision | None:
        task = self.denylist.configs.get(digest)
        if task is not None and not self._served_task(task):
            return refuse("config", "the config of a benchmark image", task)
        task = self.denylist.layers.get(digest)
        if task is not None and not self._served_task(task):
            return refuse("layer", "a content layer of a benchmark image", task)
        # Some registries serve a manifest on the blobs endpoint too; no pull
        # needs that, so a benchmark manifest is refused there under any
        # name (the mini manifests are served on the manifests endpoint).
        task = self.denylist.digests.get(digest)
        if task is not None:
            return refuse("digest", "a benchmark image manifest", task)
        return None

    def check_manifest(self, name: Name, digest: str, body: bytes, exception: bool) -> Decision:
        """Content level decision on the resolved manifest bytes."""
        allowed_digests = (
            set((self.denylist.exception_digests.get(name.canonical) or {}))
            if exception
            else set()
        )
        task = self.denylist.digests.get(digest)
        if task is not None and digest not in allowed_digests:
            return refuse("digest", "a benchmark image digest", task)
        try:
            manifest = json.loads(body)
        except ValueError:
            return refuse("manifest-invalid", "the upstream manifest is not JSON")
        if not isinstance(manifest, dict):
            return refuse("manifest-invalid", "the upstream manifest is not an object")
        for child in manifest.get("manifests") or ():
            child_digest = child.get("digest") if isinstance(child, dict) else None
            if not isinstance(child_digest, str):
                return refuse("manifest-invalid", "an index entry names no digest")
            task = self.denylist.digests.get(child_digest)
            if task is not None and child_digest not in allowed_digests:
                return refuse("child-digest", "an index entry is a benchmark image", task)
        config = manifest.get("config")
        if isinstance(config, dict) and isinstance(config.get("digest"), str):
            task = self.denylist.configs.get(config["digest"])
            if task is not None and not self._served_task(task):
                return refuse("config", "the image config of a benchmark image", task)
        blobs = [
            layer.get("digest")
            for layer in manifest.get("layers") or ()
            if isinstance(layer, dict)
        ] + [
            layer.get("blobSum")
            for layer in manifest.get("fsLayers") or ()
            if isinstance(layer, dict)
        ]
        for blob in blobs:
            task = self.denylist.layers.get(blob) if isinstance(blob, str) else None
            if task is not None and not self._served_task(task):
                return refuse("layer", "a content layer of a benchmark image", task)
        return ALLOW

    @staticmethod
    def amd64_child(body: bytes) -> str | None:
        """The linux/amd64 entry of an index (what E2B builds and the harness
        reads), or None for an image manifest or an index without one."""
        try:
            manifest = json.loads(body)
        except ValueError:
            return None
        if not isinstance(manifest, dict):
            return None
        for entry in manifest.get("manifests") or ():
            platform = entry.get("platform") if isinstance(entry, dict) else None
            if isinstance(platform, dict) and (platform.get("os"), platform.get("architecture")) == (
                "linux", "amd64"
            ) and isinstance(entry.get("digest"), str) and is_digest(entry["digest"]):
                return entry["digest"]
        return None

    def check_blob(self, name: Name, digest: str) -> Decision:
        """Content rules of a blob (name rules are in ``check_name``)."""
        found = self._blob_rule(digest, name)
        return found if found is not None else ALLOW

    # -- offline references (CLI check, audit) -------------------------------------

    def check_path_name(self, path_name: str, reference: str) -> tuple[Name | None, Decision]:
        try:
            name = split_name(path_name)
        except RefError as error:
            return None, refuse("name-invalid", str(error))
        return name, self.check_name(name, reference, "manifest")

    def check_reference(self, ref: str, gate_hosts: Iterable[str], path_key: str | None = None) -> dict[str, Any]:
        """Offline name and digest decision for a reference Work used."""
        try:
            parsed = parse_reference(ref)
        except RefError as error:
            return {"ref": ref, "decision": "refused", "rule": "name-invalid", "reason": str(error)}
        hosts = {h.lower() for h in gate_hosts}
        through_gate = parsed.domain.lower() in hosts
        remote = parsed.remote
        if through_gate and path_key:
            key, slash, rest = remote.partition("/")
            if key != path_key or not slash:
                return {"ref": ref, "through_gate": True, "decision": "refused", "rule": "path-key",
                        "reason": "the path key is missing or wrong"}
            remote = rest
        path_name = remote if through_gate else f"{parsed.domain}/{remote}"
        name, decision = self.check_path_name(path_name, parsed.reference)
        out = {"ref": ref, "through_gate": through_gate, **decision.as_log()}
        if name is not None:
            out["repository"] = name.canonical
        out["reference"] = parsed.reference
        return out
