"""Image names and references as the image gate sees them.

Work names an image through the gate as

    <gate host>[/<path key>]/<upstream registry>/<repository>[:tag|@sha256:...]

or, for Docker Hub, without the registry component (``<gate host>/ubuntu:22.04``
is ``docker.io/library/ubuntu:22.04``). The harness splits such a reference
into ``domain = <gate host>`` and ``remote = everything after it``
(``RSI-Harness/src/rsi_harness/runtime/sandbox_images.py:52-93``); the gate
receives the remote as the ``<name>`` of ``/v2/<name>/manifests/<reference>``.

Policy decisions use a canonical repository: Docker Hub aliases fold into
``docker.io`` with the ``library/`` default, and ``mirror.gcr.io`` (a pull
through cache of Docker Hub) folds into ``docker.io`` as well, so a denied
Docker Hub repository is denied under either spelling.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

DIGEST_RE = re.compile(r"^sha256:[a-f0-9]{64}$")
TAG_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$")
_COMPONENT = r"[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*"
REMOTE_RE = re.compile(rf"^{_COMPONENT}(?:/{_COMPONENT})*$")
_HOST_COMPONENT = r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?"
HOST_RE = re.compile(
    rf"^(?:{_HOST_COMPONENT}(?:\.{_HOST_COMPONENT})*|\[[a-fA-F0-9:]+\])(?::[0-9]+)?$"
)

DOCKER_HUB = "docker.io"
DOCKER_HUB_ALIASES = frozenset(
    {"docker.io", "index.docker.io", "registry-1.docker.io", "registry.hub.docker.com"}
)
# Registries that serve Docker Hub content under Docker Hub's names. Their
# names fold into docker.io for policy; their requests still go to them.
HUB_MIRRORS = frozenset({"mirror.gcr.io"})
MAX_NAME = 255


class RefError(ValueError):
    """A name or reference the gate cannot interpret (NAME_INVALID)."""


def is_digest(value: str) -> bool:
    return bool(DIGEST_RE.match(value))


def looks_like_host(component: str) -> bool:
    return component == "localhost" or "." in component or ":" in component


@dataclass(frozen=True)
class Name:
    """One repository as requested through the gate."""

    registry: str  # upstream registry key, e.g. docker.io, mirror.gcr.io, ghcr.io
    remote: str  # repository path at that registry, e.g. library/ubuntu

    @property
    def policy_registry(self) -> str:
        return DOCKER_HUB if self.registry in HUB_MIRRORS else self.registry

    @property
    def canonical(self) -> str:
        """``registry/repository`` with mirror aliases folded (policy key)."""
        return f"{self.policy_registry}/{self.remote}"

    @property
    def upstream_name(self) -> str:
        """``registry/repository`` as requested (log key)."""
        return f"{self.registry}/{self.remote}"


def split_name(path_name: str) -> Name:
    """The gate path name (``/v2/<path_name>/...``) as registry and remote."""
    if not path_name or len(path_name) > MAX_NAME:
        raise RefError("repository name is empty or too long")
    first, slash, rest = path_name.partition("/")
    if slash and looks_like_host(first):
        registry, remote = first.lower(), rest
        if not HOST_RE.match(registry):
            raise RefError(f"invalid registry host {first!r}")
    else:
        registry, remote = DOCKER_HUB, path_name
    if registry in DOCKER_HUB_ALIASES:
        registry = DOCKER_HUB
    if (registry == DOCKER_HUB or registry in HUB_MIRRORS) and "/" not in remote:
        remote = "library/" + remote
    if not REMOTE_RE.match(remote):
        raise RefError(f"invalid repository name {remote!r}")
    return Name(registry=registry, remote=remote)


def canonical_repository(repository: str) -> str:
    """Canonical form of a ``registry/repository`` or a bare Docker name."""
    return split_name(repository).canonical


@dataclass(frozen=True)
class Reference:
    """A full image reference ``domain/remote[:tag|@digest]``."""

    domain: str
    remote: str
    reference: str  # tag or digest

    @property
    def text(self) -> str:
        sep = "@" if is_digest(self.reference) else ":"
        return f"{self.domain}/{self.remote}{sep}{self.reference}"


def parse_reference(value: str) -> Reference:
    """The harness's reference grammar (``sandbox_images.pull_reference``):
    docker's defaults, sha256 digests only, a tag defaults to ``latest``."""
    if not isinstance(value, str) or not 1 <= len(value) <= 256:
        raise RefError("unsupported image reference")
    named, at, digest = value.partition("@")
    if at and not is_digest(digest):
        raise RefError("image digests must be sha256")
    first, slash, rest = named.partition("/")
    if not slash:
        domain, remote = DOCKER_HUB, "library/" + named
    elif looks_like_host(first) or first == "index.docker.io" or first.lower() != first:
        domain, remote = (DOCKER_HUB if first == "index.docker.io" else first), rest
    else:
        domain, remote = DOCKER_HUB, named
    if domain == DOCKER_HUB and "/" not in remote:
        remote = "library/" + remote
    remote, colon, tag = remote.partition(":")
    if not HOST_RE.match(domain) or not REMOTE_RE.match(remote):
        raise RefError("unsupported image reference")
    if colon and not TAG_RE.match(tag):
        raise RefError("unsupported image tag")
    if len(domain + "/" + remote) > MAX_NAME:
        raise RefError("image name too long")
    return Reference(domain=domain, remote=remote, reference=digest if at else tag if colon else "latest")


def normalize_text(text: str) -> str:
    """Lower case with every name or tag separator as ``-``, for the
    instance and task matchers (``django__django-12050``,
    ``django_1776_django-12050`` and ``django.django_12050`` all contain
    ``django-12050`` after this)."""
    return re.sub(r"[^a-z0-9]+", "-", text.lower())
