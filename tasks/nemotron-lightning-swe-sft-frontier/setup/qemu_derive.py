#!/usr/bin/env python3
"""Derived qemu images of TB2.1 (work package 16; DESIGN_v3 9.2, decision 7).

qemu-startup and qemu-alpine-ssh are Debian bullseye images whose apt
sources name deb.debian.org and security.debian.org.  Those hosts no longer
serve the bullseye security pool files (the index still lists them, the
files answer 404), so E2B provisioning and the verifiers' apt steps fail on
the official images, while archive.debian.org serves the same files.  This
tool derives one image per task without any container daemon, in plain
Python over the OCI distribution API:

1. read the upstream image by digest (``upstream.ref`` of the two ``derived``
   entries of tests/assets/images.json) and check every body against its
   digest;
2. replay the apt source files of all layers in order (whiteouts and opaque
   directories honoured) to get the files the image ends with;
3. rewrite the Debian hosts in those files to archive.debian.org
   (``RECIPE``); the new layer holds exactly the files whose bytes change,
   as a ustar archive with a fixed mtime, owner and mode and no directory
   entries, compressed as gzip stored blocks written here, so no zlib build
   can change a digest;
4. append that layer: the manifest gains one layer descriptor and a new
   config descriptor, the config gains one diff_id and one history entry,
   and ``diff_check`` refuses any other difference before anything is
   pushed;
5. push the blobs (present ones are skipped, the sibling repository is
   used for cross repository mounts) and the manifest by tag, then read the
   manifest back by digest;
6. write the input file of ``setup/gen_pins.py --derived``.

A refusal of the destination (401 or 403 on any write) stops the run at
once; the tool never falls back to another destination.  Newly created
packages may be private: ``verify`` reports whether an anonymous read works,
which E2B template builds and the broker's anonymous config read need.
``verify`` exits 0 when every image reads back and passes the checks
anonymously or with the given credentials, 1 when a check fails and 3 when
an image is not anonymously readable and no credentials were given (the
check is pending).

Usage (task root relative paths):

  python setup/qemu_derive.py derive --cache DIR                      build and check only
  python setup/qemu_derive.py derive --cache DIR --dest REGISTRY/NAMESPACE --tag TAG \\
      --user LOGIN --password-stdin --record setup/qemu-derived.json   build, push, record
  python setup/qemu_derive.py verify --record setup/qemu-derived.json [--cache DIR]

Registries on a loopback address may be reached over plain http with
``--plain-http`` (tests).  Nothing else in this file names a host of the
operator.
"""

from __future__ import annotations

import argparse
import base64
import copy
import dataclasses
import hashlib
import http.client
import io
import json
import os
import re
import struct
import sys
import tarfile
import time
import urllib.parse
import zlib
from pathlib import Path

TASK_ROOT = Path(__file__).resolve().parents[1]
IMAGES = TASK_ROOT / "tests" / "assets" / "images.json"
DERIVED = ("qemu-alpine-ssh", "qemu-startup")

DOCKER_MANIFEST = "application/vnd.docker.distribution.manifest.v2+json"
DOCKER_LIST = "application/vnd.docker.distribution.manifest.list.v2+json"
OCI_MANIFEST = "application/vnd.oci.image.manifest.v1+json"
OCI_INDEX = "application/vnd.oci.image.index.v1+json"
ACCEPT = ", ".join((DOCKER_MANIFEST, OCI_MANIFEST, OCI_INDEX, DOCKER_LIST))
GZIP_LAYER = {
    DOCKER_MANIFEST: "application/vnd.docker.image.rootfs.diff.tar.gzip",
    OCI_MANIFEST: "application/vnd.oci.image.layer.v1.tar+gzip",
}
REGISTRY_HOSTS = {"docker.io": "registry-1.docker.io", "index.docker.io": "registry-1.docker.io"}
LOOPBACK = re.compile(r"^(127\.\d+\.\d+\.\d+|localhost|\[::1\])(:\d+)?$")
DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")

# The derivation recipe.  Its sha256 is recorded with every derived image;
# change RECIPE["id"] together with any rule.
FIXED_MTIME = 0
FIXED_UID = 0
FIXED_GID = 0
FIXED_MODE = 0o644
RECIPE = {
    "id": "apt-archive-r1",
    "files": ["etc/apt/sources.list", "etc/apt/sources.list.d/*.list", "etc/apt/sources.list.d/*.sources"],
    "hosts": ["deb.debian.org", "security.debian.org", "httpredir.debian.org", "ftp.debian.org"],
    "target": "archive.debian.org",
    "suites": ["bullseye", "bullseye-backports", "bullseye-security", "bullseye-updates"],
    "layer": {"format": "ustar", "mtime": FIXED_MTIME, "uid": FIXED_UID, "gid": FIXED_GID,
              "mode": FIXED_MODE, "directories": False, "compression": "gzip stored blocks"},
}
RECIPE_SHA256 = hashlib.sha256(json.dumps(RECIPE, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
HISTORY_BY = "d153 qemu_derive " + RECIPE["id"] + ": Debian apt sources moved to archive.debian.org"

CHUNK = 1 << 20


class DeriveError(RuntimeError):
    """The upstream image or the derivation is not what this tool expects."""


class RegistryError(RuntimeError):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


class Refused(RegistryError):
    """The destination refused a write (401 or 403).  Stop, never retry elsewhere."""


def sha256_digest(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


# == deterministic layer ====================


def gzip_stored(data: bytes) -> bytes:
    """A gzip member whose deflate stream is stored blocks only (RFC 1951
    3.2.4): header with mtime 0, no name, XFL 0, OS 255; then CRC32 and size.
    The bytes depend on ``data`` alone."""
    out = bytearray(b"\x1f\x8b\x08\x00\x00\x00\x00\x00\x00\xff")
    view = memoryview(data)
    size = len(data)
    if size == 0:
        out += b"\x01\x00\x00\xff\xff"
    position = 0
    while position < size:
        chunk = view[position : position + 0xFFFF]
        position += len(chunk)
        out.append(1 if position >= size else 0)
        out += struct.pack("<HH", len(chunk), len(chunk) ^ 0xFFFF)
        out += chunk
    out += struct.pack("<II", zlib.crc32(data) & 0xFFFFFFFF, size & 0xFFFFFFFF)
    return bytes(out)


def layer_tar(files: dict[str, bytes]) -> bytes:
    """ustar archive of exactly ``files`` (path -> bytes), sorted by path,
    regular files only, fixed mtime, owner and mode, no directory entries."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w", format=tarfile.USTAR_FORMAT) as tar:
        for path in sorted(files):
            data = files[path]
            info = tarfile.TarInfo(path)
            info.type = tarfile.REGTYPE
            info.size = len(data)
            info.mtime = FIXED_MTIME
            info.mode = FIXED_MODE
            info.uid, info.gid = FIXED_UID, FIXED_GID
            info.uname = info.gname = ""
            tar.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


# == apt source files ====================


def is_apt_source(path: str) -> bool:
    if path == "etc/apt/sources.list":
        return True
    parent, _, name = path.rpartition("/")
    return parent == "etc/apt/sources.list.d" and name.endswith((".list", ".sources")) and not name.startswith(".")


def normalize(name: str) -> str:
    while name.startswith("./"):
        name = name[2:]
    return name.strip("/")


def replay_apt_sources(layers: list[Path]) -> dict[str, tuple[tarfile.TarInfo, bytes]]:
    """The apt source files the image ends with: every layer in order, a
    whiteout removes a path and everything below it, an opaque directory
    marker removes everything below its directory from the lower layers."""
    state: dict[str, tuple[tarfile.TarInfo, bytes]] = {}

    def drop(prefix: str) -> None:
        for path in [p for p in state if p == prefix or p.startswith(prefix + "/")]:
            del state[path]

    for blob in layers:
        added: dict[str, tuple[tarfile.TarInfo, bytes]] = {}
        opaque: list[str] = []
        removed: list[str] = []
        with tarfile.open(blob, mode="r|*") as tar:
            for member in tar:
                path = normalize(member.name)
                parent, _, name = path.rpartition("/")
                if name == ".wh..wh..opq":
                    opaque.append(parent)
                    continue
                if name.startswith(".wh."):
                    removed.append((parent + "/" if parent else "") + name[4:])
                    continue
                if not is_apt_source(path):
                    continue
                if not member.isreg():
                    raise DeriveError(f"{blob.name}: apt source {path} is not a regular file (type {member.type!r})")
                handle = tar.extractfile(member)
                added[path] = (copy.copy(member), handle.read() if handle else b"")
        # Within one layer the whiteouts and opaque markers apply to the
        # lower layers only (OCI image spec, layer changesets).
        for directory in opaque:
            drop(directory)
        for path in removed:
            drop(path)
        state.update(added)
    return state


_URL = re.compile(r"\b(https?)://(deb|security|httpredir|ftp)\.debian\.org(/[^\s\]]*)?")


def _rewrite_url(match: re.Match) -> str:
    scheme, host, path = match.group(1), match.group(2), match.group(3) or ""
    if host == "security" and path.strip("/") in ("", "debian-security"):
        path = "/debian-security" + ("/" if path.endswith("/") and path.strip("/") else "")
    return f"{scheme}://{RECIPE['target']}{path}"


def _one_line_suite(line: str) -> str | None:
    tokens = line.split()
    index = 1
    if index < len(tokens) and tokens[index].startswith("["):
        while index < len(tokens) and not tokens[index].endswith("]"):
            index += 1
        index += 1
    return tokens[index + 1] if index + 1 < len(tokens) else None


def rewrite_sources(path: str, text: str) -> str:
    """Rewrite the Debian hosts of one apt source file; comments and other
    hosts stay byte identical.  Refuses suites archive.debian.org may lack
    and any Debian host left behind."""
    deb822 = path.endswith(".sources")
    out = []
    for line in text.splitlines(keepends=True):
        stripped = line.lstrip()
        if deb822:
            key = stripped.split(":", 1)[0].strip().lower() if ":" in stripped else ""
            if key == "uris":
                line = _URL.sub(_rewrite_url, line)
        elif stripped.split(None, 1)[:1] in (["deb"], ["deb-src"]):
            new = _URL.sub(_rewrite_url, line)
            if new != line:
                suite = _one_line_suite(stripped)
                if suite not in RECIPE["suites"]:
                    raise DeriveError(f"{path}: suite {suite!r} is not one archive.debian.org is known to serve")
            line = new
        out.append(line)
    result = "".join(out)
    if deb822 and result != text:
        for line in result.splitlines():
            if line.lower().startswith("suites:"):
                for suite in line.split(":", 1)[1].split():
                    if suite not in RECIPE["suites"]:
                        raise DeriveError(f"{path}: suite {suite!r} is not one archive.debian.org is known to serve")
    for line in result.splitlines():
        body = line.split("#", 1)[0]
        if any(host in body for host in RECIPE["hosts"]):
            raise DeriveError(f"{path}: a Debian host is left after the rewrite: {line.strip()!r}")
    return result


def changed_files(state: dict[str, tuple[tarfile.TarInfo, bytes]]) -> tuple[dict[str, bytes], list[dict]]:
    files: dict[str, bytes] = {}
    listing = []
    for path in sorted(state):
        member, data = state[path]
        new = rewrite_sources(path, data.decode("utf-8")).encode("utf-8")
        if new == data:
            continue
        if (member.mode & 0o7777, member.uid, member.gid) != (FIXED_MODE, FIXED_UID, FIXED_GID):
            raise DeriveError(
                f"{path}: upstream mode {oct(member.mode)} owner {member.uid}:{member.gid} differs from the fixed "
                f"{oct(FIXED_MODE)} {FIXED_UID}:{FIXED_GID}; the layer would change more than the bytes"
            )
        files[path] = new
        listing.append({"path": path, "size": len(new), "sha256": hashlib.sha256(new).hexdigest(),
                        "upstream_sha256": hashlib.sha256(data).hexdigest(), "mode": oct(FIXED_MODE),
                        "uid": FIXED_UID, "gid": FIXED_GID, "mtime": FIXED_MTIME})
    if not files:
        raise DeriveError("no apt source file names a Debian host; nothing to derive")
    return files, listing


# == registry client ====================


def parse_ref(ref: str) -> tuple[str, str, str]:
    """``host/repo@sha256:..`` or ``host/repo:tag`` -> (host, repo, reference)."""
    name, at, digest = ref.partition("@")
    if at:
        reference = digest
    else:
        slash = name.rfind("/")
        colon = name.rfind(":")
        if colon > slash:
            name, reference = name[:colon], name[colon + 1 :]
        else:
            reference = "latest"
    host, _, repository = name.partition("/")
    if not repository or ("." not in host and ":" not in host and host != "localhost"):
        raise DeriveError(f"{ref}: a registry host is required")
    return host, repository, reference


def _challenge(header: str) -> tuple[str, dict[str, str]]:
    scheme, _, rest = header.strip().partition(" ")
    params = dict(re.findall(r'(\w+)="([^"]*)"', rest))
    return scheme.lower(), params


class Registry:
    """A minimal OCI distribution client: bearer and basic auth, manual
    redirects (credentials never follow a redirect to another host),
    streamed blob transfers."""

    def __init__(self, host: str, *, plain_http: bool = False, user: str | None = None,
                 password: str | None = None, timeout: float = 600.0, log=None):
        self.host = REGISTRY_HOSTS.get(host, host)
        if plain_http and not LOOPBACK.match(self.host):
            raise DeriveError("plain http is allowed only for a loopback registry")
        self.scheme = "http" if plain_http else "https"
        self.user, self.password = user, password
        self.timeout = timeout
        self.log = log or (lambda text: None)
        self._tokens: dict[tuple[str, ...], str] = {}
        self._basic = False

    def _secret_free(self, text: str) -> str:
        for secret in [self.password, *self._tokens.values()]:
            if secret:
                text = text.replace(secret, "***")
        return text

    def _connection(self, scheme: str, netloc: str) -> http.client.HTTPConnection:
        if scheme == "https":
            return http.client.HTTPSConnection(netloc, timeout=self.timeout, blocksize=CHUNK)
        return http.client.HTTPConnection(netloc, timeout=self.timeout, blocksize=CHUNK)

    def _token(self, params: dict[str, str], scopes: tuple[str, ...]) -> str:
        key = scopes
        if key in self._tokens:
            return self._tokens[key]
        realm = params.get("realm")
        if not realm:
            raise RegistryError("bearer challenge without realm")
        query = [("service", params["service"])] if params.get("service") else []
        query += [("scope", scope) for scope in scopes] or ([("scope", params["scope"])] if params.get("scope") else [])
        url = realm + ("&" if "?" in realm else "?") + urllib.parse.urlencode(query)
        headers = {}
        if self.user is not None and self.password is not None:
            headers["Authorization"] = "Basic " + base64.b64encode(f"{self.user}:{self.password}".encode()).decode()
        status, _, body = self._raw("GET", url, headers, None, follow=True)
        if status in (401, 403):
            raise Refused(f"token endpoint refused {' '.join(scopes)}: HTTP {status}", status)
        if status != 200:
            raise RegistryError(f"token endpoint: HTTP {status}", status)
        data = json.loads(body)
        token = data.get("token") or data.get("access_token")
        if not token:
            raise RegistryError("token endpoint returned no token")
        self._tokens[key] = token
        return token

    def _raw(self, method, url, headers, body, *, follow, sink=None):
        """One request with manual redirects; returns (status, headers, body).
        ``body`` is None, bytes or a Path (streamed); ``sink`` receives the
        response body in chunks instead of it being returned."""
        for _ in range(6):
            parts = urllib.parse.urlsplit(url)
            connection = self._connection(parts.scheme, parts.netloc)
            target = parts.path + ("?" + parts.query if parts.query else "")
            try:
                if isinstance(body, Path):
                    with body.open("rb") as stream:
                        headers = dict(headers, **{"Content-Length": str(body.stat().st_size)})
                        connection.request(method, target, body=stream, headers=headers)
                        response = connection.getresponse()
                else:
                    if body is not None:
                        headers = dict(headers, **{"Content-Length": str(len(body))})
                    connection.request(method, target, body=body, headers=headers)
                    response = connection.getresponse()
                status = response.status
                response_headers = {k.lower(): v for k, v in response.getheaders()}
                if follow and status in (301, 302, 303, 307, 308) and "location" in response_headers:
                    response.read()
                    location = urllib.parse.urljoin(url, response_headers["location"])
                    if urllib.parse.urlsplit(location).netloc != parts.netloc:
                        headers = {k: v for k, v in headers.items() if k.lower() != "authorization"}
                    url = location
                    if status == 303:
                        method, body = "GET", None
                    continue
                if sink is not None and status == 200:
                    while True:
                        chunk = response.read(CHUNK)
                        if not chunk:
                            break
                        sink(chunk)
                    return status, response_headers, b""
                return status, response_headers, response.read()
            finally:
                connection.close()
        raise RegistryError(f"too many redirects for {method} {url}")

    def request(self, method: str, path: str, *, scopes: tuple[str, ...], headers=None, body=None,
                sink=None, follow: bool = True):
        url = path if "://" in path else f"{self.scheme}://{self.host}{path}"
        headers = dict(headers or {})
        cached = self._tokens.get(scopes)
        if cached:
            headers["Authorization"] = "Bearer " + cached
        elif self._basic:
            headers["Authorization"] = "Basic " + base64.b64encode(f"{self.user}:{self.password}".encode()).decode()
        status, response_headers, data = self._raw(method, url, headers, body, follow=follow, sink=sink)
        if status == 401 and "www-authenticate" in response_headers:
            scheme, params = _challenge(response_headers["www-authenticate"])
            if scheme == "bearer":
                self._tokens.pop(scopes, None)  # a cached token may have expired
                headers["Authorization"] = "Bearer " + self._token(params, scopes)
            elif scheme == "basic" and self.user is not None and self.password is not None:
                self._basic = True
                headers["Authorization"] = "Basic " + base64.b64encode(f"{self.user}:{self.password}".encode()).decode()
            else:
                raise Refused(f"{method} {path}: HTTP 401 ({scheme} auth without credentials)", 401)
            status, response_headers, data = self._raw(method, url, headers, body, follow=follow, sink=sink)
        return status, response_headers, data

    def error(self, what: str, status: int, data: bytes) -> RegistryError:
        text = self._secret_free(data[:600].decode("utf-8", "replace"))
        cls = Refused if status in (401, 403) else RegistryError
        return cls(f"{what}: HTTP {status} {text}".strip(), status)

    # reads

    def manifest(self, repository: str, reference: str) -> tuple[bytes, str]:
        scopes = (f"repository:{repository}:pull",)
        status, headers, data = self.request("GET", f"/v2/{repository}/manifests/{reference}", scopes=scopes,
                                             headers={"Accept": ACCEPT})
        if status != 200:
            raise self.error(f"manifest {repository}@{reference}", status, data)
        if reference.startswith("sha256:") and sha256_digest(data) != reference:
            raise DeriveError(f"manifest {repository}@{reference}: body does not hash to its digest")
        media = headers.get("content-type", "").split(";")[0].strip() or json.loads(data).get("mediaType", "")
        return data, media

    def blob_to(self, repository: str, digest: str, target: Path) -> Path:
        if target.is_file() and file_digest(target) == digest:
            return target
        target.parent.mkdir(parents=True, exist_ok=True)
        partial = target.with_name(target.name + ".part")
        hasher = hashlib.sha256()
        with partial.open("wb") as stream:
            def sink(chunk: bytes) -> None:
                hasher.update(chunk)
                stream.write(chunk)
            status, _, data = self.request("GET", f"/v2/{repository}/blobs/{digest}",
                                           scopes=(f"repository:{repository}:pull",), sink=sink)
        if status != 200:
            partial.unlink(missing_ok=True)
            raise self.error(f"blob {repository}@{digest}", status, data)
        if "sha256:" + hasher.hexdigest() != digest:
            partial.unlink(missing_ok=True)
            raise DeriveError(f"blob {repository}@{digest}: body does not hash to its digest")
        os.replace(partial, target)
        return target

    def has_blob(self, repository: str, digest: str, scopes: tuple[str, ...]) -> bool:
        status, _, data = self.request("HEAD", f"/v2/{repository}/blobs/{digest}", scopes=scopes)
        if status == 200:
            return True
        if status == 404:
            return False
        raise self.error(f"HEAD blob {repository}@{digest}", status, data)

    # writes

    def push_blob(self, repository: str, digest: str, source: Path | bytes, *, mount_from: str | None) -> str:
        """Returns how the blob got there: present, mounted or uploaded."""
        scopes = (f"repository:{repository}:pull,push",)
        if mount_from:
            scopes += (f"repository:{mount_from}:pull",)
        if self.has_blob(repository, digest, scopes):
            return "present"
        location = None
        if mount_from:
            query = urllib.parse.urlencode({"mount": digest, "from": mount_from})
            status, headers, data = self.request("POST", f"/v2/{repository}/blobs/uploads/?{query}", scopes=scopes,
                                                 body=b"", follow=False)
            if status == 201:
                return "mounted"
            if status != 202:
                raise self.error(f"mount {digest} into {repository}", status, data)
            location = headers.get("location")
        if location is None:
            status, headers, data = self.request("POST", f"/v2/{repository}/blobs/uploads/", scopes=scopes,
                                                 body=b"", follow=False)
            if status != 202 or "location" not in headers:
                raise self.error(f"start upload of {digest} into {repository}", status, data)
            location = headers["location"]
        url = urllib.parse.urljoin(f"{self.scheme}://{self.host}/", location)
        url += ("&" if "?" in url else "?") + urllib.parse.urlencode({"digest": digest})
        status, _, data = self.request("PUT", url, scopes=scopes, body=source, follow=False,
                                       headers={"Content-Type": "application/octet-stream"})
        if status not in (201, 204):
            raise self.error(f"upload {digest} into {repository}", status, data)
        return "uploaded"

    def push_manifest(self, repository: str, tag: str, body: bytes, media: str) -> str:
        scopes = (f"repository:{repository}:pull,push",)
        status, headers, data = self.request("PUT", f"/v2/{repository}/manifests/{tag}", scopes=scopes, body=body,
                                             headers={"Content-Type": media}, follow=False)
        if status not in (200, 201):
            raise self.error(f"manifest {repository}:{tag}", status, data)
        reported = headers.get("docker-content-digest")
        if reported and reported != sha256_digest(body):
            raise DeriveError(f"{repository}:{tag}: the registry reports digest {reported}, not {sha256_digest(body)}")
        return sha256_digest(body)


def file_digest(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(CHUNK), b""):
            hasher.update(chunk)
    return "sha256:" + hasher.hexdigest()


# == derivation ====================


@dataclasses.dataclass
class Derived:
    task: str
    upstream_ref: str
    upstream_manifest: bytes
    upstream_config: bytes
    manifest: bytes
    media: str
    config: bytes
    layer: bytes
    layer_tar: bytes
    files: list[dict]
    blobs: dict[str, Path]  # upstream layer digest -> cached file

    @property
    def digest(self) -> str:
        return sha256_digest(self.manifest)

    @property
    def config_digest(self) -> str:
        return sha256_digest(self.config)

    @property
    def layer_digest(self) -> str:
        return sha256_digest(self.layer)

    @property
    def diff_id(self) -> str:
        return sha256_digest(self.layer_tar)


def derive_bytes(upstream_manifest: bytes, media: str, upstream_config: bytes, layer: bytes,
                 layer_tar_bytes: bytes) -> tuple[bytes, bytes]:
    """The derived config and manifest bytes for one appended layer."""
    manifest = json.loads(upstream_manifest)
    config = json.loads(upstream_config)
    if media not in GZIP_LAYER or manifest.get("mediaType", media) != media:
        raise DeriveError(f"unsupported manifest media type {media!r}")
    layer_types = {entry["mediaType"] for entry in manifest["layers"]}
    if layer_types != {GZIP_LAYER[media]}:
        raise DeriveError(f"upstream layers are {sorted(layer_types)}, expected only {GZIP_LAYER[media]}")
    rootfs = config.get("rootfs") or {}
    if rootfs.get("type") != "layers" or len(rootfs.get("diff_ids", [])) != len(manifest["layers"]):
        raise DeriveError("upstream config rootfs does not match the manifest layers")
    config["rootfs"]["diff_ids"] = list(rootfs["diff_ids"]) + [sha256_digest(layer_tar_bytes)]
    history = list(config.get("history") or [])
    history.append({"created": config.get("created") or "1970-01-01T00:00:00Z", "created_by": HISTORY_BY,
                    "comment": "recipe sha256 " + RECIPE_SHA256})
    config["history"] = history
    config_bytes = json.dumps(config, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    manifest["config"] = dict(manifest["config"], size=len(config_bytes), digest=sha256_digest(config_bytes))
    manifest["layers"] = list(manifest["layers"]) + [
        {"mediaType": GZIP_LAYER[media], "size": len(layer), "digest": sha256_digest(layer)}
    ]
    manifest_bytes = json.dumps(manifest, indent=3).encode("utf-8")
    return config_bytes, manifest_bytes


def diff_check(upstream_manifest: bytes, upstream_config: bytes, manifest: bytes, config: bytes,
               layer: bytes, layer_tar_bytes: bytes, files: dict[str, bytes] | None = None) -> None:
    """Refuse any difference other than the one appended layer: the manifest
    keeps every key and every upstream layer descriptor, gains one layer and
    a config descriptor that differs only in size and digest; the config
    keeps every key, gains one diff_id and one history entry; the layer is
    a ustar of regular files only with the fixed metadata (and, when given,
    exactly ``files``)."""
    up_m, m = json.loads(upstream_manifest), json.loads(manifest)
    up_c, c = json.loads(upstream_config), json.loads(config)
    problems = []
    if set(up_m) != set(m):
        problems.append(f"manifest keys {sorted(set(up_m) ^ set(m))} differ")
    for key in up_m:
        if key not in ("config", "layers") and up_m[key] != m.get(key):
            problems.append(f"manifest {key} differs")
    if len(m.get("layers", [])) != len(up_m["layers"]) + 1 or m["layers"][:-1] != up_m["layers"]:
        problems.append("manifest layers are not the upstream layers plus one")
    else:
        expect = {"mediaType": up_m["layers"][-1]["mediaType"], "size": len(layer), "digest": sha256_digest(layer)}
        if m["layers"][-1] != expect:
            problems.append("appended layer descriptor differs from the built layer")
    config_expect = dict(up_m["config"], size=len(config), digest=sha256_digest(config))
    if m.get("config") != config_expect:
        problems.append("config descriptor differs in more than size and digest")
    if set(up_c) != set(c):
        problems.append(f"config keys {sorted(set(up_c) ^ set(c))} differ")
    for key in up_c:
        if key not in ("rootfs", "history") and up_c[key] != c.get(key):
            problems.append(f"config {key} differs")
    up_rootfs, rootfs = up_c.get("rootfs", {}), c.get("rootfs", {})
    if set(up_rootfs) != set(rootfs) or up_rootfs.get("type") != rootfs.get("type"):
        problems.append("config rootfs keys differ")
    if rootfs.get("diff_ids") != list(up_rootfs.get("diff_ids", [])) + [sha256_digest(layer_tar_bytes)]:
        problems.append("config diff_ids are not the upstream ones plus the layer's")
    up_history, history = up_c.get("history", []), c.get("history", [])
    if history[:-1] != up_history or len(history) != len(up_history) + 1 or history[-1].get("empty_layer"):
        problems.append("config history is not the upstream history plus one layer entry")
    try:
        unpacked = gzip_decompress(layer)
    except Exception as error:  # noqa: BLE001 (reported as a problem)
        problems.append(f"layer is not gzip: {error}")
        unpacked = None
    if unpacked is not None and unpacked != layer_tar_bytes:
        problems.append("layer does not decompress to its diff_id archive")
    with tarfile.open(fileobj=io.BytesIO(layer_tar_bytes), mode="r:") as tar:
        names = []
        for member in tar.getmembers():
            names.append(member.name)
            if not member.isreg() or not is_apt_source(member.name):
                problems.append(f"layer member {member.name} is not an apt source file")
            if (member.mtime, member.uid, member.gid, member.mode) != (FIXED_MTIME, FIXED_UID, FIXED_GID, FIXED_MODE):
                problems.append(f"layer member {member.name} has other than the fixed metadata")
            if files is not None and tar.extractfile(member).read() != files.get(member.name):
                problems.append(f"layer member {member.name} differs from the rewrite")
        if files is not None and sorted(names) != sorted(files):
            problems.append("layer members are not exactly the changed files")
    if problems:
        raise DeriveError("diff check failed: " + "; ".join(problems))


def gzip_decompress(data: bytes) -> bytes:
    import gzip

    return gzip.decompress(data)


def derive(task: str, upstream_ref: str, cache: Path, *, source_registry: str | None = None,
           plain_http: bool = False, log=print) -> Derived:
    host, repository, reference = parse_ref(upstream_ref)
    if not DIGEST.match(reference):
        raise DeriveError(f"{task}: upstream {upstream_ref} is not pinned by digest")
    registry = Registry(source_registry or host, plain_http=plain_http, log=log)
    manifest, media = registry.manifest(repository, reference)
    if media in (OCI_INDEX, DOCKER_LIST):
        entries = [e for e in json.loads(manifest).get("manifests", [])
                   if (e.get("platform") or {}).get("os") == "linux"
                   and (e.get("platform") or {}).get("architecture") == "amd64"]
        if len(entries) != 1:
            raise DeriveError(f"{task}: index lists {len(entries)} linux/amd64 manifests")
        manifest, media = registry.manifest(repository, entries[0]["digest"])
    parsed = json.loads(manifest)
    blobs = cache / "blobs" / "sha256"
    config_digest = parsed["config"]["digest"]
    config = registry.blob_to(repository, config_digest, blobs / config_digest.split(":", 1)[1]).read_bytes()
    layers: dict[str, Path] = {}
    for entry in parsed["layers"]:
        digest = entry["digest"]
        start = time.monotonic()
        path = registry.blob_to(repository, digest, blobs / digest.split(":", 1)[1])
        if path.stat().st_size != entry["size"]:
            raise DeriveError(f"{task}: layer {digest} size differs from its descriptor")
        layers[digest] = path
        log(f"{task}: layer {digest} {entry['size']} bytes ready ({time.monotonic() - start:.1f} s)")
    state = replay_apt_sources([layers[e["digest"]] for e in parsed["layers"]])
    files, listing = changed_files(state)
    tar_bytes = layer_tar(files)
    layer = gzip_stored(tar_bytes)
    config_bytes, manifest_bytes = derive_bytes(manifest, media, config, layer, tar_bytes)
    diff_check(manifest, config, manifest_bytes, config_bytes, layer, tar_bytes, files)
    return Derived(task, upstream_ref, manifest, config, manifest_bytes, media, config_bytes, layer, tar_bytes,
                   listing, layers)


def push(derived: Derived, registry: Registry, repository: str, tag: str, pushed: dict[str, str], log=print) -> dict:
    """Push one derived image; ``pushed`` maps blob digests already pushed in
    this run to their repository (cross repository mount source)."""
    counts = {"present": 0, "mounted": 0, "uploaded": 0}
    sources: list[tuple[str, Path | bytes]] = [(d, p) for d, p in derived.blobs.items()]
    sources += [(derived.layer_digest, derived.layer), (derived.config_digest, derived.config)]
    for digest, source in sources:
        other = pushed.get(digest)
        start = time.monotonic()
        how = registry.push_blob(repository, digest, source, mount_from=other if other != repository else None)
        counts[how] += 1
        pushed[digest] = repository
        size = source.stat().st_size if isinstance(source, Path) else len(source)
        log(f"{derived.task}: blob {digest} {size} bytes {how} ({time.monotonic() - start:.1f} s)")
    digest = registry.push_manifest(repository, tag, derived.manifest, derived.media)
    back, media = registry.manifest(repository, digest)
    if back != derived.manifest or media != derived.media:
        raise DeriveError(f"{repository}@{digest}: the manifest read back differs from the pushed one")
    return {"digest": digest, "blobs": counts}


def record_entry(derived: Derived, ref_base: str) -> dict:
    config = json.loads(derived.config).get("config") or {}
    return {
        "ref": f"{ref_base}@{derived.digest}",
        "index_digest": derived.digest,
        "amd64_digest": derived.digest,
        "env": config.get("Env") or [],
        "workdir": config.get("WorkingDir") or "",
        "upstream": {"ref": derived.upstream_ref, "config_digest": json.loads(derived.upstream_manifest)["config"]["digest"]},
        "config_digest": derived.config_digest,
        "layer": {"digest": derived.layer_digest, "diff_id": derived.diff_id, "size": len(derived.layer),
                  "files": derived.files},
        "recipe": RECIPE["id"],
        "recipe_sha256": RECIPE_SHA256,
    }


def write_json(path: Path, value) -> None:
    text = json.dumps(value, indent=2, sort_keys=True) + "\n"
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(text)
    os.chmod(temporary, 0o644)
    os.replace(temporary, path)


def load_upstreams(images: Path, tasks: list[str]) -> dict[str, str]:
    pins = json.loads(images.read_text())
    out = {}
    for task in tasks:
        pin = pins.get(task)
        if not pin or pin.get("kind") != "derived" or not (pin.get("upstream") or {}).get("ref"):
            raise DeriveError(f"{images}: {task} is not a derived entry with an upstream ref")
        out[task] = pin["upstream"]["ref"]
    return out


def read_password(args) -> str | None:
    if not args.password_stdin:
        return None
    value = sys.stdin.readline().strip()
    if not value:
        raise SystemExit("--password-stdin: nothing on stdin")
    return value


def cmd_derive(args) -> int:
    tasks = sorted(args.task or DERIVED)
    if args.record and not args.dest:
        raise SystemExit("--record needs --dest (the record names the pushed refs)")
    if args.dest and not args.tag:
        raise SystemExit("--dest needs --tag")
    upstreams = load_upstreams(args.images, tasks)
    password = read_password(args)
    results = {}
    built = {}
    for task in tasks:
        derived = derive(task, upstreams[task], args.cache, source_registry=args.source_registry,
                         plain_http=args.plain_http)
        built[task] = derived
        print(json.dumps({"task": task, "manifest": derived.digest, "config": derived.config_digest,
                          "layer": derived.layer_digest, "diff_id": derived.diff_id,
                          "files": [f["path"] for f in derived.files]}), flush=True)
    if not args.dest:
        print("built and checked; nothing pushed (no --dest)")
        return 0
    host, _, namespace = args.dest.partition("/")
    registry = Registry(host, plain_http=args.plain_http, user=args.user, password=password)
    pushed: dict[str, str] = {}
    for task in tasks:
        repository = f"{namespace}/{task}" if namespace else task
        try:
            outcome = push(built[task], registry, repository, args.tag, pushed)
        except Refused as error:
            print(f"REFUSED by the destination, stopping (nothing pushed elsewhere): {error}", file=sys.stderr)
            return 3
        results[task] = record_entry(built[task], f"{host}/{repository}")
        print(json.dumps({"task": task, "pushed": f"{host}/{repository}:{args.tag}", **outcome}), flush=True)
    if args.record:
        write_json(args.record, results)
        print(f"recorded {args.record}")
    return 0


def cmd_verify(args) -> int:
    record = json.loads(args.record.read_text())
    if sorted(record) != sorted(DERIVED) and not args.task:
        raise SystemExit(f"{args.record}: expected exactly {list(DERIVED)}")
    password = read_password(args)
    failed = pending = False
    for task in sorted(args.task or record):
        entry = record[task]
        host, repository, digest = parse_ref(entry["ref"])
        anonymous = Registry(host, plain_http=args.plain_http)
        public = True
        try:
            manifest, media = anonymous.manifest(repository, digest)
            reader = anonymous
        except RegistryError as error:
            public = False
            if args.user is None or password is None:
                pending = True
                print(json.dumps({"task": task, "ref": entry["ref"], "public": False,
                                  "check": "pending: no anonymous read and no credentials", "status": error.status}))
                continue
            reader = Registry(host, plain_http=args.plain_http, user=args.user, password=password)
            manifest, media = reader.manifest(repository, digest)
        parsed = json.loads(manifest)
        cache = args.cache or Path(os.environ.get("TMPDIR", "/tmp")) / "d153-qemu-verify"
        config = reader.blob_to(repository, parsed["config"]["digest"],
                                cache / "blobs" / "sha256" / parsed["config"]["digest"].split(":", 1)[1]).read_bytes()
        layer_digest = parsed["layers"][-1]["digest"]
        layer = reader.blob_to(repository, layer_digest,
                               cache / "blobs" / "sha256" / layer_digest.split(":", 1)[1]).read_bytes()
        up_host, up_repository, up_digest = parse_ref(entry["upstream"]["ref"])
        upstream = Registry(args.source_registry or up_host, plain_http=args.plain_http)
        up_manifest, _ = upstream.manifest(up_repository, up_digest)
        up_config_digest = json.loads(up_manifest)["config"]["digest"]
        up_config = upstream.blob_to(up_repository, up_config_digest,
                                     cache / "blobs" / "sha256" / up_config_digest.split(":", 1)[1]).read_bytes()
        tar_bytes = gzip_decompress(layer)
        problems = []
        try:
            diff_check(up_manifest, up_config, manifest, config, layer, tar_bytes)
        except DeriveError as error:
            problems.append(str(error))
        with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:") as tar:
            got = {m.name: hashlib.sha256(tar.extractfile(m).read()).hexdigest() for m in tar.getmembers()}
        if got != {f["path"]: f["sha256"] for f in entry["layer"]["files"]}:
            problems.append("layer files differ from the record")
        if (sha256_digest(layer), sha256_digest(tar_bytes)) != (entry["layer"]["digest"], entry["layer"]["diff_id"]):
            problems.append("layer digests differ from the record")
        cfg = json.loads(config).get("config") or {}
        if (cfg.get("Env") or []) != entry["env"] or (cfg.get("WorkingDir") or "") != entry["workdir"]:
            problems.append("env or workdir differ from the record")
        failed |= bool(problems)
        print(json.dumps({"task": task, "ref": entry["ref"], "public": public,
                          "check": "ok" if not problems else problems}))
    if failed:
        return 1
    return 3 if pending else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("derive", "verify"):
        p = sub.add_parser(name)
        p.add_argument("--images", type=Path, default=IMAGES, help="tests/assets/images.json")
        p.add_argument("--task", action="append", choices=DERIVED, help="default: both derived tasks")
        p.add_argument("--cache", type=Path, help="content addressed blob cache")
        p.add_argument("--source-registry", help="read the upstream image from this registry host instead")
        p.add_argument("--plain-http", action="store_true", help="plain http for loopback registries only")
        p.add_argument("--user", help="destination login")
        p.add_argument("--password-stdin", action="store_true", help="read the destination password from stdin")
        if name == "derive":
            p.add_argument("--dest", help="REGISTRY/NAMESPACE; the repository is NAMESPACE/<task>")
            p.add_argument("--tag")
            p.add_argument("--record", type=Path, help="write the gen_pins.py --derived input here")
        else:
            p.add_argument("--record", type=Path, required=True)
    args = parser.parse_args(argv)
    if args.command == "derive":
        if args.cache is None:
            parser.error("derive needs --cache")
        return cmd_derive(args)
    return cmd_verify(args)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (DeriveError, RegistryError) as error:
        print(f"qemu_derive: {error}", file=sys.stderr)
        sys.exit(3 if isinstance(error, Refused) else 2)
