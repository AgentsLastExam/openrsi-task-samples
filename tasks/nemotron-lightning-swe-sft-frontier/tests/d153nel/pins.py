"""Image pin lookup for the d153 sandbox backend (interface I12).

``images.json`` (``tests/assets/images.json`` for the Judge,
``environment/swebench/images.json`` for Work) maps a Harbor task name to
the image the task runs on::

    {<task>: {ref, index_digest, amd64_digest, env, workdir, kind,
              source_tag, template, [upstream]}}

``kind`` is ``swe`` (SWE-bench Verified), ``tb`` (Terminal-Bench 2.1) or
``derived`` (the two qemu tasks whose apt sources are moved to the Debian
archive). A ``derived`` entry whose ``ref`` is still null is pending: the
backend refuses that task until the derived image is pushed and its pins
are filled.

NeMo Evaluator names the image of a sandbox in three ways, and the lookup
accepts all of them:

* SWE-bench Verified tasks have a Dockerfile with extra layers, so NEL uses
  a built tag ``nel-harbor/<dataset>/<task>:<12 hex>``
  (``environments/harbor.py`` ``_built_image_tag``); the task name is the
  middle path component, and the agent spec also carries
  ``HARBOR_TASK_DIR`` whose basename is the task name.
* Terminal-Bench 2.1 tasks name ``docker_image`` in ``task.toml``, which
  equals ``source_tag``.
* Every NEL spec of a Harbor task has ``environment_dir`` =
  ``<task dir>/environment``.

Standard library only (the same file is a byte copy under
``tests/d153nel/``).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Iterable, Mapping

KINDS = ("swe", "tb", "derived")
_REF = re.compile(r"^[a-z0-9.-]+(?::[0-9]+)?/[a-z0-9._/-]+@sha256:[0-9a-f]{64}$")
_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
_ENV_ITEM = re.compile(r"^[^=\x00]+=[^\x00]*$")
_NEL_BUILT = re.compile(r"^nel-harbor/[^/]+/(?P<task>[^/:]+):[0-9a-z]+$")
REQUIRED = ("ref", "index_digest", "amd64_digest", "env", "workdir", "kind", "source_tag")


class PinError(ValueError):
    """``images.json`` is malformed, or a task has no usable pin."""


@dataclass(frozen=True)
class Pin:
    """One task's image pin."""

    task: str
    ref: str | None
    index_digest: str | None
    amd64_digest: str | None
    env: tuple[str, ...]
    workdir: str
    kind: str
    source_tag: str
    template: str | None = None
    upstream_ref: str | None = None

    @property
    def pending(self) -> bool:
        """A derived image whose digest is not known yet."""
        return self.ref is None

    def env_dict(self) -> dict[str, str]:
        """The image config ``Env`` as a mapping (later entries win, as in
        Docker)."""
        out: dict[str, str] = {}
        for item in self.env:
            key, _, value = item.partition("=")
            out[key] = value
        return out


def _check_entry(task: str, entry: Any) -> Pin:
    if not isinstance(entry, Mapping):
        raise PinError(f"{task}: entry is not an object")
    missing = [key for key in REQUIRED if key not in entry]
    if missing:
        raise PinError(f"{task}: missing {missing}")
    kind = entry["kind"]
    if kind not in KINDS:
        raise PinError(f"{task}: unknown kind {kind!r}")
    ref = entry["ref"]
    if ref is None:
        if kind != "derived":
            raise PinError(f"{task}: only a derived image may have a null ref")
        if entry["index_digest"] is not None or entry["amd64_digest"] is not None:
            raise PinError(f"{task}: a pending derived pin must have null digests")
    else:
        if not isinstance(ref, str) or not _REF.match(ref):
            raise PinError(f"{task}: ref {ref!r} is not registry/repo@sha256:<64 hex>")
        for key in ("index_digest", "amd64_digest"):
            if not isinstance(entry[key], str) or not _DIGEST.match(entry[key]):
                raise PinError(f"{task}: {key} {entry[key]!r} is not sha256:<64 hex>")
        if not ref.endswith("@" + entry["index_digest"]):
            raise PinError(f"{task}: ref does not name its index digest")
    env = entry["env"]
    if not isinstance(env, list) or not all(isinstance(i, str) and _ENV_ITEM.match(i) for i in env):
        raise PinError(f"{task}: env must be a list of KEY=VALUE strings")
    workdir = entry["workdir"]
    if not isinstance(workdir, str) or not workdir.startswith("/"):
        raise PinError(f"{task}: workdir must be absolute")
    if not isinstance(entry["source_tag"], str) or not entry["source_tag"]:
        raise PinError(f"{task}: source_tag must be a nonempty string")
    upstream = entry.get("upstream")
    upstream_ref = upstream.get("ref") if isinstance(upstream, Mapping) else None
    return Pin(
        task=task,
        ref=ref,
        index_digest=entry["index_digest"],
        amd64_digest=entry["amd64_digest"],
        env=tuple(env),
        workdir=workdir,
        kind=kind,
        source_tag=entry["source_tag"],
        template=entry.get("template"),
        upstream_ref=upstream_ref,
    )


class PinTable:
    """All pins of one ``images.json``, with the lookups the backend needs."""

    def __init__(self, pins: Iterable[Pin], source: str = "<memory>") -> None:
        self.source = source
        self._by_task: dict[str, Pin] = {}
        self._by_tag: dict[str, Pin] = {}
        for pin in pins:
            if pin.task in self._by_task:
                raise PinError(f"duplicate task {pin.task}")
            self._by_task[pin.task] = pin
            for tag in (pin.source_tag, pin.ref):
                if tag:
                    other = self._by_tag.setdefault(tag, pin)
                    if other is not pin:
                        raise PinError(f"{tag} names both {other.task} and {pin.task}")

    @classmethod
    def from_mapping(cls, data: Any, source: str = "<memory>") -> "PinTable":
        if not isinstance(data, Mapping) or not data:
            raise PinError(f"{source}: expected a nonempty object of task pins")
        return cls((_check_entry(task, entry) for task, entry in sorted(data.items())), source)

    @classmethod
    def load(cls, path: str | Path) -> "PinTable":
        path = Path(path)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            raise PinError(f"cannot read image pins {path}: {error}") from error
        return cls.from_mapping(data, str(path))

    def __len__(self) -> int:
        return len(self._by_task)

    def __contains__(self, task: object) -> bool:
        return task in self._by_task

    def get(self, task: str) -> Pin | None:
        return self._by_task.get(task)

    def by_tag(self, tag: str) -> Pin | None:
        return self._by_tag.get(tag)

    def counts(self) -> dict[str, int]:
        out = {kind: 0 for kind in KINDS}
        for pin in self._by_task.values():
            out[pin.kind] += 1
        return out

    def pending(self) -> list[str]:
        """Tasks refused until their derived image is pinned."""
        return sorted(task for task, pin in self._by_task.items() if pin.pending)

    @staticmethod
    def task_name(image: str | None, env: Mapping[str, str] | None, environment_dir: str | None) -> str | None:
        """The Harbor task a NEL spec belongs to, or None when the spec
        carries no task identity (then only a tag lookup can resolve it)."""
        task_dir = (env or {}).get("HARBOR_TASK_DIR")
        if task_dir:
            return PurePosixPath(task_dir.rstrip("/")).name or None
        if environment_dir:
            path = PurePosixPath(environment_dir.rstrip("/"))
            if path.name == "environment" and path.parent.name:
                return path.parent.name
        match = _NEL_BUILT.match(image or "")
        if match:
            return match.group("task")
        return None

    def for_spec(self, image: str | None, env: Mapping[str, str] | None = None,
                 environment_dir: str | None = None) -> Pin:
        """Resolve a NEL ``SandboxSpec`` (its image, env and environment
        dir) to a pin. Raises ``PinError`` when nothing matches or when the
        task identity and the image tag disagree."""
        task = self.task_name(image, env, environment_dir)
        by_task = self._by_task.get(task) if task else None
        by_tag = self._by_tag.get(image or "")
        if by_task is not None and by_tag is not None and by_task is not by_tag:
            raise PinError(f"spec image {image!r} names {by_tag.task}, but the task is {by_task.task}")
        pin = by_task or by_tag
        if pin is None:
            raise PinError(f"no image pin for task {task!r} (image {image!r}) in {self.source}")
        return pin
