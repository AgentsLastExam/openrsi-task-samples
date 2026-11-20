"""Offline tests of the operator tooling (work package 16).

Run from the task root: ``python -m pytest setup/tests/test_operator_tools.py``.
Everything runs offline with the standard library and pytest: an in process
OCI registry (plus a second server standing in for a blob CDN), fake
Daytona clients and a fake ``rsi-submit``.  Opt in live checks:

* ``D153_QEMU_LIVE=1``: ``qemu_derive.py verify`` against the pushed refs of
  ``setup/qemu-derived.json`` (network; reports public or pending).
* The Daytona tools (``daytona_prewarm.py``, ``daytona_reap.py``,
  ``daytona_ops.py``, ``daytona_ledger.py``, ``daytona_quota.py``,
  ``daytona_egress.py``, ``daytona_live_checks.py``) run here against a
  fake client that behaves as the organization's key of 2026-10-30 (no
  delete, no listing) or, with ``can_delete`` and ``can_list``, as its key
  of 2026-11-04; their live runs are ``daytona_live_checks.py`` and the
  egress probe (no Daytona call from the test suite).
* ``D153_M1_FORBID``: comma separated site strings that must not occur in
  this package's files.
"""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import http.server
import io
import json
import os
import re
import shlex
import stat
import subprocess
import sys
import tarfile
import threading
import time
import tomllib
import types
import urllib.parse
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
REPO = ROOT.parent
SETUP = ROOT / "setup"
sys.path.insert(0, str(SETUP))

import daytona_egress  # noqa: E402
import daytona_ledger  # noqa: E402
import daytona_live_checks  # noqa: E402
import daytona_ops  # noqa: E402
import daytona_prewarm  # noqa: E402
import daytona_quota  # noqa: E402
import daytona_reap  # noqa: E402
import gen_pins  # noqa: E402
import image_survey  # noqa: E402
import qemu_derive  # noqa: E402
import stub_native  # noqa: E402
import workspace  # noqa: E402

STUB = SETUP / "calibration-agent" / "codex"
RECORD = SETUP / "qemu-derived.json"
IMAGES = ROOT / "tests" / "assets" / "images.json"
OWN_FILES = [
    SETUP / "daytona_prewarm.py", SETUP / "qemu_derive.py", SETUP / "daytona_reap.py", SETUP / "daytona_ops.py",
    SETUP / "daytona_ledger.py", SETUP / "daytona_quota.py", SETUP / "daytona_egress.py", STUB,
    SETUP / "workspace.py", SETUP / "image_survey.py", SETUP / "daytona_live_checks.py",
    SETUP / "stub_native.py", Path(__file__),
]
DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")


def sha(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


# == an in process OCI registry ====================================================


class RegistryState:
    def __init__(self, *, auth: tuple[str, str] | None = None, refuse_push: bool = False, private: bool = False):
        self.blobs: dict[str, dict[str, bytes]] = {}
        self.manifests: dict[str, dict[str, tuple[bytes, str]]] = {}
        self.uploads: dict[str, str] = {}
        self.events: list[tuple[str, str, int]] = []
        self.auth = auth
        self.refuse_push = refuse_push
        self.private = private  # pull needs the credentials too (a new private package)
        self.tokens: dict[str, set[str]] = {}
        self.cdn_port: int | None = None
        self.port: int | None = None
        self.lock = threading.Lock()

    def put_blob(self, repository: str, data: bytes) -> str:
        digest = sha(data)
        self.blobs.setdefault(repository, {})[digest] = data
        return digest

    def put_manifest(self, repository: str, reference: str, data: bytes, media: str) -> str:
        store = self.manifests.setdefault(repository, {})
        store[reference] = (data, media)
        store[sha(data)] = (data, media)
        return sha(data)

    def find_blob(self, digest: str) -> bytes | None:
        for blobs in self.blobs.values():
            if digest in blobs:
                return blobs[digest]
        return None


PATH = re.compile(r"^/v2/(?P<name>.+?)/(?P<kind>manifests|blobs/uploads|blobs)(?:/(?P<ref>[^/?]*))?$")


def make_handler(state: RegistryState):
    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def reply(self, status: int, body: bytes = b"", headers: dict | None = None):
            with state.lock:
                state.events.append((self.command, self.path, status))
            self.send_response(status)
            for key, value in (headers or {}).items():
                self.send_header(key, value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def body(self) -> bytes:
            length = int(self.headers.get("Content-Length") or 0)
            return self.rfile.read(length) if length else b""

        def authorized(self, repository: str, action: str) -> bool:
            if state.auth is None:
                return True
            header = self.headers.get("Authorization", "")
            if header.startswith("Bearer ") and f"{repository}:{action}" in state.tokens.get(header[7:], set()):
                return True
            challenge = (f'Bearer realm="http://127.0.0.1:{state.port}/token",service="fake",'
                         f'scope="repository:{repository}:{action}"')
            self.reply(401, b'{"errors":[{"code":"UNAUTHORIZED"}]}', {"WWW-Authenticate": challenge})
            return False

        def token(self):
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            header = self.headers.get("Authorization", "")
            basic = None
            if header.startswith("Basic "):
                import base64
                basic = tuple(base64.b64decode(header[6:]).decode().split(":", 1))
            granted = set()
            for scope in query.get("scope", []):
                _, repository, actions = scope.split(":")
                for action in actions.split(","):
                    if (action == "pull" and (not state.private or basic == state.auth)) or \
                            (basic == state.auth and action == "push"):
                        granted.add(f"{repository}:{action}")
            token = uuid.uuid4().hex
            state.tokens[token] = granted
            self.reply(200, json.dumps({"token": token}).encode(), {"Content-Type": "application/json"})

        def route(self):
            path = urllib.parse.urlsplit(self.path).path
            if path == "/token":
                return self.token()
            if path == "/v2/":
                return self.reply(200, b"{}")
            match = PATH.match(path)
            if not match:
                return self.reply(404)
            return match.group("name"), match.group("kind"), match.group("ref") or ""

        def do_GET(self):
            routed = self.route()
            if not isinstance(routed, tuple):
                return
            name, kind, ref = routed
            if not self.authorized(name, "pull"):
                return
            if kind == "manifests":
                found = state.manifests.get(name, {}).get(ref)
                if not found:
                    return self.reply(404, b'{"errors":[{"code":"MANIFEST_UNKNOWN"}]}')
                return self.reply(200, found[0], {"Content-Type": found[1], "Docker-Content-Digest": sha(found[0])})
            if kind == "blobs":
                if ref not in state.blobs.get(name, {}):
                    return self.reply(404, b'{"errors":[{"code":"BLOB_UNKNOWN"}]}')
                if state.cdn_port:
                    return self.reply(307, b"", {"Location": f"http://127.0.0.1:{state.cdn_port}/cdn/{ref}"})
                return self.reply(200, state.blobs[name][ref])
            return self.reply(404)

        def do_HEAD(self):
            routed = self.route()
            if not isinstance(routed, tuple):
                return
            name, kind, ref = routed
            if not self.authorized(name, "pull"):
                return
            if kind == "blobs":
                data = state.blobs.get(name, {}).get(ref)
                if data is None:
                    return self.reply(404)
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                with state.lock:
                    state.events.append(("HEAD", self.path, 200))
                return None
            return self.reply(404)

        def do_POST(self):
            routed = self.route()
            if not isinstance(routed, tuple):
                return
            name, kind, _ = routed
            self.body()
            if kind != "blobs/uploads" or not self.authorized(name, "push"):
                return None if kind == "blobs/uploads" else self.reply(404)
            if state.refuse_push:
                return self.reply(403, b'{"errors":[{"code":"DENIED","message":"permission_denied: write_package"}]}')
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            if "mount" in query:
                digest, source = query["mount"][0], query.get("from", [""])[0]
                if digest in state.blobs.get(source, {}):
                    state.blobs.setdefault(name, {})[digest] = state.blobs[source][digest]
                    return self.reply(201, b"", {"Location": f"/v2/{name}/blobs/{digest}"})
            upload = uuid.uuid4().hex
            state.uploads[upload] = name
            return self.reply(202, b"", {"Location": f"/v2/{name}/blobs/uploads/{upload}?state=x"})

        def do_PUT(self):
            routed = self.route()
            if not isinstance(routed, tuple):
                return
            name, kind, ref = routed
            data = self.body()
            if not self.authorized(name, "push"):
                return None
            if kind == "blobs/uploads":
                query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
                digest = query.get("digest", [""])[0]
                if state.uploads.get(ref) != name or sha(data) != digest:
                    return self.reply(400, b'{"errors":[{"code":"DIGEST_INVALID"}]}')
                state.blobs.setdefault(name, {})[digest] = data
                return self.reply(201, b"", {"Location": f"/v2/{name}/blobs/{digest}"})
            if kind == "manifests":
                media = self.headers.get("Content-Type", "")
                manifest = json.loads(data)
                missing = [d["digest"] for d in [manifest["config"], *manifest["layers"]]
                           if d["digest"] not in state.blobs.get(name, {})]
                if missing:
                    return self.reply(400, json.dumps({"errors": [{"code": "BLOB_UNKNOWN", "detail": missing}]}).encode())
                digest = state.put_manifest(name, ref, data, media)
                return self.reply(201, b"", {"Docker-Content-Digest": digest})
            return self.reply(404)

    return Handler


def make_cdn(state: RegistryState):
    class Cdn(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def do_GET(self):
            digest = self.path.rsplit("/", 1)[-1]
            data = state.find_blob(digest)
            if self.headers.get("Authorization"):
                status, data = 400, b"credentials must not follow a redirect"
            elif data is None:
                status, data = 404, b""
            else:
                status = 200
            with state.lock:
                state.events.append(("CDN", self.path, status))
            self.send_response(status)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    return Cdn


@pytest.fixture
def registry_factory():
    servers = []

    def start(**kwargs) -> RegistryState:
        state = RegistryState(**{k: v for k, v in kwargs.items() if k != "cdn"})
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), make_handler(state))
        state.port = server.server_address[1]
        servers.append(server)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        if kwargs.get("cdn"):
            cdn = http.server.ThreadingHTTPServer(("127.0.0.1", 0), make_cdn(state))
            state.cdn_port = cdn.server_address[1]
            servers.append(cdn)
            threading.Thread(target=cdn.serve_forever, daemon=True).start()
        return state

    yield start
    for server in servers:
        server.shutdown()
        server.server_close()


# == synthetic upstream images ====================

SOURCES_LIST = (
    "# deb http://snapshot.debian.org/archive/debian/20251020T000000Z bullseye main\n"
    "deb http://deb.debian.org/debian bullseye main\n"
    "# deb http://snapshot.debian.org/archive/debian-security/20251020T000000Z bullseye-security main\n"
    "deb http://deb.debian.org/debian-security bullseye-security main\n"
    "deb http://deb.debian.org/debian bullseye-updates main\n"
)
EXTRA_SOURCES = "Types: deb\nURIs: http://deb.debian.org/debian\nSuites: bullseye bullseye-updates\nComponents: main\n"


def tar_layer(entries: list[tuple]) -> bytes:
    """entries: (name, data | None for a directory, mode)."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w", format=tarfile.PAX_FORMAT) as tar:
        for name, data, mode in entries:
            info = tarfile.TarInfo(name)
            info.mtime = 1760918400
            info.mode = mode
            if data is None:
                info.type = tarfile.DIRTYPE
                tar.addfile(info)
            else:
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def upstream_layers() -> list[bytes]:
    one = tar_layer([
        ("etc", None, 0o755), ("etc/apt", None, 0o755), ("etc/apt/sources.list.d", None, 0o755),
        ("etc/apt/sources.list", SOURCES_LIST.encode(), 0o644),
        ("etc/apt/sources.list.d/old.list", b"deb http://deb.debian.org/debian bullseye-backports main\n", 0o644),
        ("etc/apt/sources.list.d/other.list", b"deb http://example.org/repo bullseye main\n", 0o644),
        ("etc/debian_version", b"11.11\n", 0o644), ("usr/bin/tool", b"#!/bin/sh\n", 0o755),
    ])
    two = tar_layer([
        ("etc/apt/sources.list.d/.wh.old.list", b"", 0o644),
        ("etc/apt/sources.list.d/extra.sources", EXTRA_SOURCES.encode(), 0o644),
        ("app", None, 0o755), ("app/data", b"x" * 70000, 0o644),
    ])
    three = tar_layer([("app/more", b"more\n", 0o644)])
    return [one, two, three]


def seed_upstream(state: RegistryState, repository: str, label: str, layers: list[bytes]) -> str:
    compressed = [gzip.compress(layer, mtime=0) for layer in layers]
    config = {
        "architecture": "amd64",
        "config": {"Env": ["PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"], "Cmd": ["bash"],
                   "WorkingDir": "/app", "Labels": {"project": label}},
        "created": "2025-10-22T02:39:30.549436451Z",
        "history": [{"created": "2025-10-20T00:00:00Z", "created_by": f"layer {i}"} for i in range(len(layers))],
        "os": "linux",
        "rootfs": {"type": "layers", "diff_ids": [sha(layer) for layer in layers]},
    }
    config_bytes = json.dumps(config, separators=(",", ":")).encode()
    config_digest = state.put_blob(repository, config_bytes)
    descriptors = []
    for blob in compressed:
        descriptors.append({"mediaType": qemu_derive.GZIP_LAYER[qemu_derive.DOCKER_MANIFEST], "size": len(blob),
                            "digest": state.put_blob(repository, blob)})
    manifest = {"schemaVersion": 2, "mediaType": qemu_derive.DOCKER_MANIFEST,
                "config": {"mediaType": "application/vnd.docker.container.image.v1+json", "size": len(config_bytes),
                           "digest": config_digest},
                "layers": descriptors}
    manifest_bytes = json.dumps(manifest, indent=3).encode()
    return state.put_manifest(repository, "20251031", manifest_bytes, qemu_derive.DOCKER_MANIFEST)


def images_fixture(tmp_path: Path, state: RegistryState) -> Path:
    layers = upstream_layers()
    images = {}
    for task in qemu_derive.DERIVED:
        digest = seed_upstream(state, f"upstream/{task}", task, layers)
        images[task] = {"kind": "derived", "ref": None, "upstream": {"ref": f"127.0.0.1:{state.port}/upstream/{task}@{digest}"}}
    path = tmp_path / "images.json"
    path.write_text(json.dumps(images))
    return path


def derive_cli(images: Path, cache: Path, state: RegistryState, record: Path | None, *extra) -> int:
    argv = ["derive", "--images", str(images), "--cache", str(cache), "--plain-http"]
    if record is not None:
        argv += ["--dest", f"127.0.0.1:{state.port}/openrsi-test", "--tag", "20251031-archive", "--record", str(record)]
    return qemu_derive.main(argv + list(extra))


# == qemu_derive =======================================================================


@pytest.mark.parametrize("size", [0, 1, 1000, 65535, 65536, 200001])
def test_gzip_stored_is_valid_and_deterministic(size):
    data = os.urandom(size)
    blob = qemu_derive.gzip_stored(data)
    assert gzip.decompress(blob) == data
    assert blob == qemu_derive.gzip_stored(data)
    assert blob[:10] == b"\x1f\x8b\x08\x00\x00\x00\x00\x00\x00\xff"  # no name, mtime 0, OS 255


def test_rewrite_sources_one_line_and_deb822():
    out = qemu_derive.rewrite_sources("etc/apt/sources.list", SOURCES_LIST)
    assert out.splitlines()[0] == SOURCES_LIST.splitlines()[0]  # comments stay byte identical
    assert "deb http://archive.debian.org/debian bullseye main" in out
    assert "deb http://archive.debian.org/debian-security bullseye-security main" in out
    assert "deb http://archive.debian.org/debian bullseye-updates main" in out
    assert "deb.debian.org" not in "".join(l for l in out.splitlines() if not l.startswith("#"))
    sec = qemu_derive.rewrite_sources("etc/apt/sources.list", "deb [arch=amd64] https://security.debian.org bullseye-security main\n")
    assert sec == "deb [arch=amd64] https://archive.debian.org/debian-security bullseye-security main\n"
    src = qemu_derive.rewrite_sources("etc/apt/sources.list",
                                      "deb-src [ arch=amd64 ] http://security.debian.org/debian-security bullseye-security main\n")
    assert "http://archive.debian.org/debian-security" in src
    assert qemu_derive.rewrite_sources("x.list", "deb http://example.org/r bullseye main\n") == "deb http://example.org/r bullseye main\n"
    deb822 = qemu_derive.rewrite_sources("etc/apt/sources.list.d/debian.sources", EXTRA_SOURCES)
    assert "URIs: http://archive.debian.org/debian" in deb822 and "Suites: bullseye bullseye-updates" in deb822
    with pytest.raises(qemu_derive.DeriveError, match="suite"):
        qemu_derive.rewrite_sources("etc/apt/sources.list", "deb http://deb.debian.org/debian bookworm main\n")
    with pytest.raises(qemu_derive.DeriveError, match="suite"):
        qemu_derive.rewrite_sources("a.sources", "URIs: http://deb.debian.org/debian\nSuites: trixie\n")


def test_replay_honours_whiteouts_and_opaque_dirs(tmp_path):
    layers = upstream_layers() + [tar_layer([
        ("etc/apt/sources.list.d/.wh..wh..opq", b"", 0o644),
        ("etc/apt/sources.list.d/new.list", b"deb http://deb.debian.org/debian bullseye main\n", 0o644),
    ])]
    paths = []
    for index, layer in enumerate(layers):
        path = tmp_path / f"layer{index}.tar.gz"
        path.write_bytes(gzip.compress(layer))
        paths.append(path)
    state = qemu_derive.replay_apt_sources(paths[:3])
    assert sorted(state) == ["etc/apt/sources.list", "etc/apt/sources.list.d/extra.sources",
                             "etc/apt/sources.list.d/other.list"]
    state = qemu_derive.replay_apt_sources(paths)
    assert sorted(state) == ["etc/apt/sources.list", "etc/apt/sources.list.d/new.list"]
    files, listing = qemu_derive.changed_files(qemu_derive.replay_apt_sources(paths[:3]))
    assert sorted(files) == ["etc/apt/sources.list", "etc/apt/sources.list.d/extra.sources"]
    assert all(entry["mode"] == "0o644" and entry["uid"] == 0 and entry["mtime"] == 0 for entry in listing)


def check_one_layer_diff(state: RegistryState, task: str, entry: dict, upstream_digest: str):
    """Independent of qemu_derive.diff_check: compare the pushed image with
    its upstream field by field."""
    repository = f"openrsi-test/{task}"
    digest = entry["ref"].rsplit("@", 1)[1]
    manifest_bytes, media = state.manifests[repository][digest]
    assert media == qemu_derive.DOCKER_MANIFEST and sha(manifest_bytes) == digest == entry["index_digest"]
    assert state.manifests[repository]["20251031-archive"][0] == manifest_bytes
    up_bytes, _ = state.manifests[f"upstream/{task}"][upstream_digest]
    manifest, upstream = json.loads(manifest_bytes), json.loads(up_bytes)
    assert manifest["layers"][:-1] == upstream["layers"] and len(manifest["layers"]) == len(upstream["layers"]) + 1
    assert {k: v for k, v in manifest.items() if k not in ("config", "layers")} == \
        {k: v for k, v in upstream.items() if k not in ("config", "layers")}
    assert {k: v for k, v in manifest["config"].items() if k not in ("size", "digest")} == \
        {k: v for k, v in upstream["config"].items() if k not in ("size", "digest")}
    config = json.loads(state.blobs[repository][manifest["config"]["digest"]])
    up_config = json.loads(state.blobs[f"upstream/{task}"][upstream["config"]["digest"]])
    for key in up_config:
        if key not in ("rootfs", "history"):
            assert config[key] == up_config[key], key
    assert set(config) == set(up_config)
    layer = state.blobs[repository][manifest["layers"][-1]["digest"]]
    archive = gzip.decompress(layer)
    assert config["rootfs"]["diff_ids"] == up_config["rootfs"]["diff_ids"] + [sha(archive)]
    assert config["history"][:-1] == up_config["history"] and len(config["history"]) == len(up_config["history"]) + 1
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        members = tar.getmembers()
        assert [m.name for m in members] == ["etc/apt/sources.list", "etc/apt/sources.list.d/extra.sources"]
        for member in members:
            assert member.isreg() and (member.mtime, member.uid, member.gid, member.mode) == (0, 0, 0, 0o644)
            assert member.uname == member.gname == ""
            data = tar.extractfile(member).read().decode()
            assert "archive.debian.org" in data and "deb.debian.org" not in data.replace("# deb", "")
    return manifest


def test_derive_against_local_registry_yields_one_layer_diff(tmp_path, registry_factory):
    state = registry_factory(cdn=True)
    images = images_fixture(tmp_path, state)
    record = tmp_path / "record.json"
    assert derive_cli(images, tmp_path / "cache", state, record) == 0
    pins = json.loads(images.read_text())
    entries = json.loads(record.read_text())
    assert sorted(entries) == sorted(qemu_derive.DERIVED)
    for task, entry in entries.items():
        assert DIGEST.match(entry["index_digest"]) and entry["index_digest"] == entry["amd64_digest"]
        assert entry["ref"] == f"127.0.0.1:{state.port}/openrsi-test/{task}@{entry['index_digest']}"
        assert entry["env"] == ["PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"]
        assert entry["workdir"] == "/app" and entry["recipe_sha256"] == qemu_derive.RECIPE_SHA256
        upstream_digest = pins[task]["upstream"]["ref"].rsplit("@", 1)[1]
        check_one_layer_diff(state, task, entry, upstream_digest)
    # the shared upstream layers and the new layer were uploaded once, then mounted
    uploads = [e for e in state.events if e[0] == "PUT" and "/blobs/uploads/" in e[1] and e[2] == 201]
    mounts = [e for e in state.events if e[0] == "POST" and "mount=" in e[1] and e[2] == 201]
    assert len(mounts) == 4 and len(uploads) == 4 + 2  # 3 layers + new layer, then 2 configs
    # every blob GET went through the CDN redirect without credentials
    assert any(e[0] == "CDN" and e[2] == 200 for e in state.events)
    assert not any(e[0] == "CDN" and e[2] != 200 for e in state.events)


def test_derive_is_reproducible(tmp_path, registry_factory):
    state = registry_factory()
    images = images_fixture(tmp_path, state)
    first, second = tmp_path / "first.json", tmp_path / "second.json"
    assert derive_cli(images, tmp_path / "cache1", state, first) == 0
    assert derive_cli(images, tmp_path / "cache2", state, second) == 0
    assert first.read_bytes() == second.read_bytes()
    # a second push finds every blob present
    assert any(e[0] == "HEAD" and e[2] == 200 for e in state.events)


def test_verify_reads_back_and_reports_public(tmp_path, registry_factory, capsys):
    state = registry_factory()
    images = images_fixture(tmp_path, state)
    record = tmp_path / "record.json"
    assert derive_cli(images, tmp_path / "cache", state, record) == 0
    capsys.readouterr()
    assert qemu_derive.main(["verify", "--record", str(record), "--plain-http", "--cache", str(tmp_path / "v")]) == 0
    lines = [json.loads(l) for l in capsys.readouterr().out.splitlines()]
    assert [(l["task"], l["public"], l["check"]) for l in lines] == [(t, True, "ok") for t in sorted(qemu_derive.DERIVED)]


def test_bearer_auth_push_with_password_on_stdin(tmp_path, registry_factory, monkeypatch, capsys):
    state = registry_factory(auth=("operator", "s3cret-token"))
    images = images_fixture(tmp_path, state)
    record = tmp_path / "record.json"
    monkeypatch.setattr(sys, "stdin", io.StringIO("s3cret-token\n"))
    assert derive_cli(images, tmp_path / "cache", state, record, "--user", "operator", "--password-stdin") == 0
    out = capsys.readouterr()
    assert "s3cret-token" not in out.out + out.err
    assert len(json.loads(record.read_text())) == 2
    # without credentials the anonymous read works (pull is granted) and verify passes
    assert qemu_derive.main(["verify", "--record", str(record), "--plain-http", "--cache", str(tmp_path / "v")]) == 0


def test_verify_of_a_private_package_is_pending_without_credentials(tmp_path, registry_factory, monkeypatch, capsys):
    source = registry_factory()
    images = images_fixture(tmp_path, source)
    private = registry_factory(auth=("operator", "pw"), private=True)
    record = tmp_path / "record.json"
    monkeypatch.setattr(sys, "stdin", io.StringIO("pw\n"))
    assert qemu_derive.main(["derive", "--images", str(images), "--cache", str(tmp_path / "cache"), "--plain-http",
                             "--dest", f"127.0.0.1:{private.port}/openrsi-test", "--tag", "t", "--record", str(record),
                             "--user", "operator", "--password-stdin"]) == 0
    assert sorted(private.manifests) == ["openrsi-test/qemu-alpine-ssh", "openrsi-test/qemu-startup"]
    capsys.readouterr()
    verify = ["verify", "--record", str(record), "--plain-http", "--cache", str(tmp_path / "v")]
    assert qemu_derive.main(verify) == 3
    lines = [json.loads(l) for l in capsys.readouterr().out.splitlines()]
    assert [(l["public"], l["check"].split(":")[0]) for l in lines] == [(False, "pending")] * 2
    monkeypatch.setattr(sys, "stdin", io.StringIO("pw\n"))
    assert qemu_derive.main(verify + ["--user", "operator", "--password-stdin"]) == 0
    lines = [json.loads(l) for l in capsys.readouterr().out.splitlines()]
    assert [(l["public"], l["check"]) for l in lines] == [(False, "ok")] * 2


def test_refused_destination_stops_without_pushing_elsewhere(tmp_path, registry_factory, capsys):
    source = registry_factory()
    images = images_fixture(tmp_path, source)
    refusing = registry_factory(auth=("operator", "pw"), refuse_push=True)
    record = tmp_path / "record.json"
    argv = ["derive", "--images", str(images), "--cache", str(tmp_path / "cache"), "--plain-http",
            "--dest", f"127.0.0.1:{refusing.port}/openrsi-test", "--tag", "t", "--record", str(record),
            "--user", "operator", "--password-stdin"]
    sys_stdin = sys.stdin
    try:
        sys.stdin = io.StringIO("pw\n")
        assert qemu_derive.main(argv) == 3
    finally:
        sys.stdin = sys_stdin
    assert "REFUSED" in capsys.readouterr().err
    assert not record.exists()
    assert not any(e[0] == "PUT" for e in refusing.events) and not refusing.manifests
    assert not any(e[0] in ("POST", "PUT") for e in source.events)


def test_diff_check_refuses_any_other_change(tmp_path, registry_factory):
    state = registry_factory()
    images = images_fixture(tmp_path, state)
    task = "qemu-startup"
    derived = qemu_derive.derive(task, json.loads(images.read_text())[task]["upstream"]["ref"], tmp_path / "c",
                                 plain_http=True, log=lambda text: None)
    config = json.loads(derived.config)
    config["config"]["Env"].append("EXTRA=1")
    with pytest.raises(qemu_derive.DeriveError, match="config config differs"):
        qemu_derive.diff_check(derived.upstream_manifest, derived.upstream_config, derived.manifest,
                               json.dumps(config).encode(), derived.layer, derived.layer_tar)
    manifest = json.loads(derived.manifest)
    manifest["layers"].insert(0, manifest["layers"][-1])
    with pytest.raises(qemu_derive.DeriveError, match="layers"):
        qemu_derive.diff_check(derived.upstream_manifest, derived.upstream_config, json.dumps(manifest).encode(),
                               derived.config, derived.layer, derived.layer_tar)
    extra = qemu_derive.layer_tar({"etc/apt/sources.list": b"x", "etc/passwd": b"root"})
    with pytest.raises(qemu_derive.DeriveError, match="etc/passwd"):
        qemu_derive.diff_check(derived.upstream_manifest, derived.upstream_config, derived.manifest, derived.config,
                               qemu_derive.gzip_stored(extra), extra)


def test_record_feeds_gen_pins(tmp_path, registry_factory):
    state = registry_factory()
    images = images_fixture(tmp_path, state)
    record = tmp_path / "record.json"
    assert derive_cli(images, tmp_path / "cache", state, record) == 0
    pins = json.loads(IMAGES.read_text())
    gen_pins.apply_derived(pins, json.loads(record.read_text()))
    shape, name, _ = gen_pins.load_template_functions(REPO / gen_pins.HARNESS_E2B)
    for task in qemu_derive.DERIVED:
        assert pins[task]["kind"] == "derived" and pins[task]["workdir"] == "/app"
        assert name("d153", pins[task]["ref"], 4, 8192).startswith("d153-")


def seed_config(state: RegistryState, repository: str, config: dict) -> tuple[str, bytes]:
    """A one layer image of ``config``: (manifest digest, config bytes)."""
    layer = gzip.compress(tar_layer([("app", None, 0o755)]), mtime=0)
    body = json.dumps(config, separators=(",", ":")).encode()
    manifest = {"schemaVersion": 2, "mediaType": qemu_derive.DOCKER_MANIFEST,
                "config": {"mediaType": "application/vnd.docker.container.image.v1+json", "size": len(body),
                           "digest": state.put_blob(repository, body)},
                "layers": [{"mediaType": qemu_derive.GZIP_LAYER[qemu_derive.DOCKER_MANIFEST], "size": len(layer),
                            "digest": state.put_blob(repository, layer)}]}
    data = json.dumps(manifest).encode()
    return state.put_manifest(repository, "latest", data, qemu_derive.DOCKER_MANIFEST), body


def test_image_survey_reads_each_config_user_digest_checked(tmp_path, registry_factory, capsys):
    state = registry_factory()
    base = {"architecture": "amd64", "os": "linux", "history": [{"created_by": "ENV USER=root"}]}
    plain, _ = seed_config(state, "swebench/plain", dict(base, config={"Env": ["A=1"]}))
    grouped, _ = seed_config(state, "tb/grouped", dict(base, config={"User": "app:app"}))
    late, late_body = seed_config(state, "tb/late", dict(base, config={"User": "1000"}))
    del state.blobs["tb/late"][sha(late_body)]  # the transient 404 of a config blob
    host = f"127.0.0.1:{state.port}"
    images = {name: {"ref": f"{host}/{repo}@{digest}", "amd64_digest": digest, "kind": "tb"}
              for name, repo, digest in (("plain", "swebench/plain", plain), ("grouped", "tb/grouped", grouped),
                                         ("late", "tb/late", late))}
    pauses = []

    def sleep(seconds):
        pauses.append(seconds)
        state.put_blob("tb/late", late_body)

    report = image_survey.survey_users(images, concurrency=2, tries=3, sleep=sleep)
    rows = {r["task"]: r for r in report["rows"]}
    assert rows["plain"]["user"] == "" and rows["plain"]["user_history"] == ["ENV USER=root"]
    assert rows["late"]["user"] == "1000" and rows["late"]["tries"] == 2 and pauses == [1.0]
    assert report["colon_users"] == ["grouped"] and report["errors"] == 0 and not report["ok"]
    assert report["users"] == {"": 1, "1000": 1, "app:app": 1}
    # gen_pins records the users only from rows that read the pin's own image, and refuses user:group
    pins = {name: dict(pin) for name, pin in images.items()}
    with pytest.raises(SystemExit, match="user:group"):
        gen_pins.users_record(pins, report)
    del pins["grouped"]
    clean = dict(report, rows=[r for r in report["rows"] if r["task"] != "grouped"])
    record = json.loads(gen_pins.users_record(pins, clean))
    assert record["images"] == 2 and record["users"]["late"]["user"] == "1000"
    assert record["users"]["plain"] == {"amd64_digest": plain, "user": "",
                                        "config_digest": rows["plain"]["config_digest"]}
    pins["late"]["amd64_digest"] = "sha256:" + "0" * 64
    with pytest.raises(SystemExit, match="another image"):
        gen_pins.users_record(pins, clean)
    with pytest.raises(SystemExit, match="covers 2 images, the pins 3"):
        gen_pins.users_record(dict(pins, grouped=images["grouped"]), clean)
    # the CLI: a user:group exits 1, a read that keeps failing exits 2
    table = tmp_path / "images.json"
    table.write_text(json.dumps(images))
    out = tmp_path / "users.json"
    assert image_survey.main(["users", "--images", str(table), "--report", str(out), "--tries", "1"]) == 1
    assert json.loads(out.read_text())["colon_users"] == ["grouped"]
    broken = dict(images, plain=dict(images["plain"], amd64_digest="sha256:" + "1" * 64))
    table.write_text(json.dumps(broken))
    assert image_survey.main(["users", "--images", str(table), "--only", "plain", "--tries", "1"]) == 2
    assert image_survey.main(["users", "--images", str(table), "--only", "nope"]) == 2


def test_parse_ref():
    assert qemu_derive.parse_ref("mirror.gcr.io/a/b@sha256:" + "0" * 64) == ("mirror.gcr.io", "a/b", "sha256:" + "0" * 64)
    assert qemu_derive.parse_ref("127.0.0.1:5000/a/b:tag") == ("127.0.0.1:5000", "a/b", "tag")
    with pytest.raises(qemu_derive.DeriveError):
        qemu_derive.parse_ref("library/qemu-startup:20251031")
    with pytest.raises(qemu_derive.DeriveError):
        qemu_derive.Registry("ghcr.io", plain_http=True)


def test_committed_record_is_consistent():
    if not RECORD.exists():
        pytest.skip("setup/qemu-derived.json not written yet")
    record = json.loads(RECORD.read_text())
    assert sorted(record) == sorted(qemu_derive.DERIVED)
    images = json.loads(IMAGES.read_text())
    layers = {entry["layer"]["digest"] for entry in record.values()}
    assert len(layers) == 1  # both images gain the same apt sources layer
    for task, entry in record.items():
        host, repository, digest = qemu_derive.parse_ref(entry["ref"])
        assert repository.endswith("/" + task) and digest == entry["index_digest"] == entry["amd64_digest"]
        assert entry["upstream"]["ref"] == images[task]["upstream"]["ref"]
        assert entry["recipe"] == qemu_derive.RECIPE["id"] and entry["recipe_sha256"] == qemu_derive.RECIPE_SHA256
        assert [f["path"] for f in entry["layer"]["files"]] == ["etc/apt/sources.list"]
        assert (entry["env"], entry["workdir"]) == (images[task]["env"], images[task]["workdir"])
        if images[task]["ref"] is not None:
            assert images[task]["ref"] == entry["ref"] and images[task]["index_digest"] == entry["index_digest"]


@pytest.mark.skipif(os.environ.get("D153_QEMU_LIVE") != "1", reason="D153_QEMU_LIVE not set")
def test_live_verify_pushed_images(tmp_path):
    proc = subprocess.run([sys.executable, str(SETUP / "qemu_derive.py"), "verify", "--record", str(RECORD),
                           "--cache", str(tmp_path)], capture_output=True, text=True, timeout=1800)
    lines = [json.loads(l) for l in proc.stdout.splitlines() if l.startswith("{")]
    assert len(lines) == 2, proc.stderr
    for line in lines:
        assert line["check"] == "ok" or str(line["check"]).startswith("pending")


# == daytona_prewarm, daytona_ops and the ledger ==========================================


class FakeDaytona:
    """The daytona_ops client protocol as the organization's key of 2026-10-30 saw Daytona (VERIFIED
    2026-10-30): a delete is refused, a listing returns nothing, a get by id or name works, and a stop removes
    an ephemeral sandbox at once (``stop_keeps`` lets a stop leave it for that many reads). ``can_delete`` and
    ``can_list`` make it the key of 2026-11-04."""

    def __init__(self, *, can_delete=False, can_list=False, fail_creates: dict | None = None, slow: float = 0.0,
                 stop_keeps: dict | None = None, stop_state: str = "stopped"):
        self.boxes: dict[str, daytona_ops.Box] = {}
        self.can_delete, self.can_list = can_delete, can_list
        self.fail = dict(fail_creates or {})
        self.slow = slow
        self.stop_keeps = dict(stop_keeps or {})
        self.stop_state = stop_state
        self.creates: list[tuple[str, str, tuple]] = []
        self.calls: list[tuple[str, str]] = []
        self.active = 0
        self.max_active = 0
        self.lock = threading.Lock()
        self.n = 0

    def create(self, name, image, shape, *, labels, ttl_minutes, timeout):
        with self.lock:
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            self.creates.append((name, image, tuple(shape)))
            self.n += 1
            sid = f"sb-{self.n}"
        try:
            time.sleep(self.slow)
            template = labels.get("d153_template", name)
            if self.fail.get(template, 0) > 0:
                self.fail[template] -= 1
                error = daytona_ops.OpsError("build failed")
                if self.fail.get("_leave"):
                    self.boxes[sid] = daytona_ops.Box(sid, name, "starting", dict(labels))
                    error.sandbox_id = sid
                raise error
            box = daytona_ops.Box(sid, name, "started", dict(labels))
            self.boxes[sid] = box
            return daytona_ops.Box(box.id, box.name, box.state, dict(box.labels))
        finally:
            with self.lock:
                self.active -= 1

    def get(self, key):
        self.calls.append(("get", key))
        for box in self.boxes.values():
            if key in (box.id, box.name):
                if box.id in self.stop_keeps:
                    if self.stop_keeps[box.id] <= 0:
                        del self.boxes[box.id]
                        return None
                    self.stop_keeps[box.id] -= 1
                return daytona_ops.Box(box.id, box.name, box.state, dict(box.labels))
        return None

    def delete(self, sid):
        self.calls.append(("delete", sid))
        if sid not in self.boxes:
            raise daytona_ops.NotFound(sid)
        if not self.can_delete:
            raise daytona_ops.Refused("Failed to remove sandbox: Access denied")
        del self.boxes[sid]

    def stop(self, sid):
        self.calls.append(("stop", sid))
        if sid not in self.boxes:
            raise daytona_ops.NotFound(sid)
        if sid in self.stop_keeps:
            self.boxes[sid].state = self.stop_state
            return
        del self.boxes[sid]  # ephemeral: gone right after its stop

    def exec(self, sid, command, *, timeout):
        self.calls.append(("exec", sid))
        if sid not in self.boxes:
            raise daytona_ops.NotFound(sid)
        if isinstance(self.exec_result, Exception):
            raise self.exec_result
        return self.exec_result

    exec_result: tuple | Exception = (0, "blocked 1.1.1.1:443 python3\nblocked pypi.org:443 curl\n"
                                         "summary tools=5 open=0\n")

    def list(self, labels):
        if not self.can_list:
            return []
        return [b for b in self.boxes.values() if all(b.labels.get(k) == v for k, v in labels.items())]


def daytona_plan(count=None):
    items, shape = daytona_prewarm.load_plan(IMAGES, ROOT / "images.manifest")
    ready = [i for i in items if not i.pending]
    return (ready if count is None else ready[:count]), shape


def test_daytona_prewarm_names_follow_the_harness_daytona_backend():
    shape_fn, name_fn, recipe = daytona_prewarm.harness_functions()
    assert recipe == "d2" and shape_fn(4, 8192, 10240) == (4, 8, 10) and shape_fn(4, 8192, 20480) == (4, 8, 20)
    items, shape = daytona_prewarm.load_plan(IMAGES, ROOT / "images.manifest")
    assert len(items) == 589 and shape == (4, 8, 10) == daytona_ops.CEILING
    pins = json.loads(IMAGES.read_text())
    for item in items:
        digest = item.ref.rsplit("@", 1)[1]
        expect = "d153-" + hashlib.sha256(f"{digest}|4|8|10|d2-us".encode()).hexdigest()[:20]
        assert item.template == expect != pins[item.task]["template"]  # the identity key keeps the E2B recipe
    assert len({i.template for i in items}) == 589
    g_shape, g_name, g_recipe = gen_pins.load_daytona_functions(REPO / gen_pins.HARNESS_DAYTONA)
    assert g_recipe == "d2-us" and g_name("d153", items[0].ref, g_shape(4, 8192, 10240)) == items[0].template
    # another region renames every template (the broker's recipe is "<RECIPE>-<target>")
    other, _ = daytona_prewarm.load_plan(IMAGES, None, target="eu", only=[items[0].task])
    assert other[0].template != items[0].template
    assert "# Daytona templates (broker memory only): prefix d153, 4 vCPU, 8 GiB, 10 GiB disk, recipe d2-us." in \
        (ROOT / "images.manifest").read_text().splitlines()


def test_daytona_tools_build_the_harness_image_form_and_refuse_the_silent_clamp():
    # the prewarm fills the same Daytona build cache entry as the broker's first pull only with the same image
    assert daytona_ops.harness_image_form() == daytona_ops.IMAGE_FORM
    source = (SETUP / "daytona_ops.py").read_text()
    assert 'sdk.Image.base(image).entrypoint(["sleep", "infinity"])' in source
    for key in ("ephemeral=True", "network_block_all=True", "public=False", 'os_user="root"'):
        assert key in source, key
    for shape in ((4, 8, 20), (8, 8, 10), (4, 16, 10)):
        with pytest.raises(daytona_ops.OpsError, match="clamp it silently"):
            daytona_ops.clamp_check(shape)
    daytona_ops.clamp_check((4, 8, 10))
    with pytest.raises(daytona_ops.OpsError):
        daytona_prewarm.Prewarm(FakeDaytona(), (4, 8, 20))


def test_daytona_prewarm_split_and_dry_run(capsys, tmp_path):
    assert daytona_prewarm.main(["--dry-run", "--split", "mini"]) == 0
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    mini = json.loads((ROOT / "tests" / "assets" / "splits.json").read_text())["datasets"]["mini"]["ids"]
    assert sorted(x["task"] for x in lines if "task" in x) == sorted(mini) and lines[-1]["counts"] == {"planned": 50}
    report = tmp_path / "report.json"
    assert daytona_prewarm.main(["--dry-run", "--report", str(report)]) == 0
    data = json.loads(report.read_text())
    assert data["counts"] == {"planned": 589} and data["shape"] == [4, 8, 10] and data["target"] == "us"
    with pytest.raises(daytona_prewarm.PlanError, match="no dataset"):
        daytona_prewarm.split_ids(["nope"])


def test_daytona_prewarm_builds_each_image_once_and_stops_with_a_key_that_may_not_delete(tmp_path):
    items, shape = daytona_plan(9)
    fake = FakeDaytona(slow=0.02)
    ledger = daytona_ledger.Ledger(tmp_path / "ledger.jsonl")
    results = daytona_prewarm.Prewarm(fake, shape, ledger=ledger, spacing=0, backoff=0, sleep=lambda s: None,
                                      out=lambda t: None).run(items)
    assert [r["status"] for r in results] == ["built"] * 9
    assert {r["cleanup"] for r in results} == {"stopped_and_gone"}
    assert len(fake.creates) == 9 and {c[2] for c in fake.creates} == {(4, 8, 10)}
    assert sorted(c[1] for c in fake.creates) == sorted(i.ref for i in items)
    assert all(c[0].startswith(next(i.template for i in items if i.ref == c[1]) + "-pw-") for c in fake.creates)
    assert 1 <= fake.max_active <= 4 and not fake.boxes
    # every delete was refused, then stopped: the ledger shows each create (name first, then id) closed
    assert sum(1 for c in fake.calls if c[0] == "delete") == 9 and sum(1 for c in fake.calls if c[0] == "stop") == 9
    records = ledger.records()
    assert [r["event"] for r in records].count("create") == 18 and [r["event"] for r in records].count("end") == 9
    assert ledger.open_entries() == []
    # a key that may delete never stops
    fake = FakeDaytona(can_delete=True)
    results = daytona_prewarm.Prewarm(fake, shape, ledger=None, spacing=0, out=lambda t: None).run(items[:2])
    assert {r["cleanup"] for r in results} == {"deleted"} and not [c for c in fake.calls if c[0] == "stop"]


def test_daytona_prewarm_warms_the_gate_names_work_pulls():
    items, shape = daytona_plan(2)
    fake = FakeDaytona()
    daytona_prewarm.Prewarm(fake, shape, spacing=0, via_gate="gate.example:8443", sleep=lambda s: None,
                            out=lambda t: None).run(items)
    assert sorted(c[1] for c in fake.creates) == sorted(f"gate.example:8443/{i.ref}" for i in items)
    for bad in ("https://gate.example", "gate.example/path", "Gate Host"):
        with pytest.raises(daytona_prewarm.PlanError):
            daytona_prewarm.Prewarm(fake, shape, via_gate=bad)


def test_daytona_prewarm_retries_and_cleans_up_a_failed_create(tmp_path):
    items, shape = daytona_plan(3)
    fake = FakeDaytona(fail_creates={items[0].template: 1, items[1].template: 99, "_leave": 1})
    ledger = daytona_ledger.Ledger(tmp_path / "ledger.jsonl")
    runner = daytona_prewarm.Prewarm(fake, shape, ledger=ledger, retries=2, spacing=0, backoff=0,
                                     sleep=lambda s: None, out=lambda t: None)
    results = {r["task"]: r for r in runner.run(items)}
    assert results[items[0].task]["status"] == "built" and results[items[0].task]["builds"] == 2
    assert results[items[1].task]["status"] == "failed" and results[items[1].task]["builds"] == 3
    assert results[items[2].task]["status"] == "built"
    # the sandboxes the failed creates left behind (found by the id the error carried) were stopped
    assert not fake.boxes and ledger.open_entries() == []
    counts = daytona_prewarm.summary(list(results.values()))
    assert daytona_prewarm.exit_status(counts, False) == 1


def test_daytona_prewarm_reports_a_leftover_and_skips_private_derived_images(tmp_path):
    items, shape = daytona_plan(1)
    fake = FakeDaytona(stop_keeps={"sb-1": 99})
    ledger = daytona_ledger.Ledger(tmp_path / "ledger.jsonl")
    result = daytona_prewarm.Prewarm(fake, shape, ledger=ledger, spacing=0, sleep=lambda s: None,
                                     out=lambda t: None).run(items)[0]
    assert result["status"] == "left" and result["cleanup"] == "leftover"
    assert [e["sandbox_id"] for e in ledger.open_entries()] == ["sb-1"]
    assert daytona_prewarm.exit_status(daytona_prewarm.summary([result]), True) == 1
    ref = "ghcr.io/example/qemu-startup@sha256:" + "1" * 64
    derived = daytona_prewarm.Item("qemu-startup", "derived", ref, "d153-x")
    fake = FakeDaytona()
    results = daytona_prewarm.Prewarm(fake, shape, spacing=0, public_check=lambda image: False,
                                      out=lambda t: None).run([derived])
    assert results[0]["status"] == "not_public" and not fake.creates
    counts = daytona_prewarm.summary(results)
    assert daytona_prewarm.exit_status(counts, False) == 3 and daytona_prewarm.exit_status(counts, True) == 0


SURVEY_OUTPUT = {
    "glibc": ("df=overlay 10475520 2621440 7854080 25% /\nglibc=glibc 2.31\nldd=ldd (Ubuntu GLIBC 2.31-0ubuntu9) 2.31\n"
              "musl=\nmissing= wget\nswe_python=yes\nuser=root\nnproc=48\ncpu_max=400000 100000\ncfs= \n"
              "py_cpus=48 48\nmemory_max=8589934592\nkernel=6.8.0\nos=ID=ubuntu VERSION_ID=\"22.04\" \n"
              "env_shell=<unset>\nenv_ps1=<unset>\nenv_home=/root\nenv_path=/usr/bin:/bin\n"
              "env_daytona=DAYTONA_SANDBOX_ID DAYTONA_SANDBOX_USER \ndone=yes\nimage_kib=3145728\n"),
    "musl": ("df=overlay 10475520 9437184 1038336 91% /\nglibc=\nldd=musl libc (x86_64)\n"
             "musl=/lib/ld-musl-x86_64.so.1\nmissing= setsid bash python3\nswe_python=no\nuser=root\nnproc=48\n"
             "cpu_max=400000 100000\ncfs= \npy_cpus=\nmemory_max=8589934592\nkernel=6.8.0\nos=ID=alpine \n"
             "env_shell=<unset>\nenv_ps1=<unset>\nenv_home=/root\nenv_path=/usr/bin:/bin\nenv_daytona=\ndone=yes\n"),
}


def test_daytona_prewarm_survey_probes_each_image_and_ends_its_sandbox(tmp_path, monkeypatch, capsys):
    items, shape = daytona_plan(3)
    fake = FakeDaytona(can_delete=True)
    outputs = iter([(0, SURVEY_OUTPUT["glibc"]), (0, SURVEY_OUTPUT["musl"]),
                    daytona_ops.OpsError("daytona DaytonaTimeoutError: exec timed out")])
    seen = []

    def exec_probe(sid, command, *, timeout):
        seen.append((sid, command, timeout))
        result = next(outputs)
        if isinstance(result, Exception):
            raise result
        return result

    fake.exec = exec_probe
    rows = []
    results = daytona_prewarm.Prewarm(fake, shape, concurrency=1, spacing=0, survey=True, sleep=lambda s: None,
                                      out=lambda t: None).run(items, sink=rows.append)
    assert rows == results and [r["status"] for r in results] == ["built"] * 3 and not fake.boxes
    assert all(command.startswith("sh -c ") and timeout == daytona_prewarm.PROBE_TIMEOUT_S
               for _, command, timeout in seen)
    glibc, musl, failed = (r["probe"] for r in results)
    assert glibc["complete"] and glibc["libc"] == "glibc 2.31" and glibc["df_used_bytes"] == 2621440 * 1024
    assert glibc["missing_d153_tools"] == ["wget"] and glibc["missing_harness_tools"] == [] and glibc["swe_python"]
    assert glibc["daytona_env_names"] == ["DAYTONA_SANDBOX_ID", "DAYTONA_SANDBOX_USER"]
    assert glibc["image_bytes"] == 3 << 30 and musl["image_bytes"] is None
    assert musl["libc"] == "musl" and musl["missing_harness_tools"] == ["setsid"]
    assert not failed["complete"] and "timed out" in failed["error"]
    summary = daytona_prewarm.survey_summary(results)
    assert not summary["ok"] and summary["incomplete"] == [items[2].task]
    assert [r["task"] for r in summary["largest_used"]] == [items[1].task, items[0].task]
    assert summary["largest_image"] == [{"task": items[0].task, "image_bytes": 3 << 30,
                                         "df_avail_bytes": 7854080 * 1024}]
    assert summary["missing_harness_tools"] == {items[1].task: ["setsid"]}
    assert summary["musl_or_old_glibc"] == {items[1].task: "musl"}
    assert summary["cpu"] == {"cpu.max 400000 100000; cfs -; nproc 48": 2}
    assert daytona_prewarm.libc_below("glibc 2.27") and not daytona_prewarm.libc_below("glibc 2.28")
    # the probe never sends a DAYTONA_* value, only names
    assert "DAYTONA_[A-Za-z0-9_]*\\)=.*/\\1/p" in daytona_prewarm.SURVEY_PROBE
    # the CLI: one JSON line per image as it ends, a new file only, never with --dry-run
    first = items[0].task
    survey = tmp_path / "survey.jsonl"
    report = tmp_path / "report.json"
    ledger = ["--ledger", str(tmp_path / "ledger.jsonl")]
    fake = FakeDaytona(can_delete=True)
    fake.exec_result = (0, SURVEY_OUTPUT["glibc"])
    monkeypatch.setattr(daytona_prewarm, "anonymously_readable", lambda ref: True)
    args = ["--only", first, "--survey", str(survey), "--report", str(report), "--spacing", "0",
            "--lock", str(tmp_path / "lock")] + ledger
    assert daytona_prewarm.main(args, client=fake) == 0
    assert [json.loads(line)["task"] for line in survey.read_text().splitlines()] == [first]
    assert json.loads(report.read_text())["survey"]["ok"] and json.loads(report.read_text())["ok"]
    assert daytona_prewarm.main(args, client=fake) == 2  # the survey file exists
    assert daytona_prewarm.main(["--dry-run", "--survey", str(tmp_path / "new.jsonl")]) == 2
    fake.exec_result = (0, "df=x\n")  # a probe that did not finish fails the survey
    args[3] = str(tmp_path / "second.jsonl")
    assert daytona_prewarm.main(args, client=fake) == 1 and not fake.boxes
    args[3] = str(tmp_path / "third.jsonl")
    assert daytona_prewarm.main(args + ["--concurrency", "17"], client=fake) == 2
    assert not (tmp_path / "third.jsonl").exists()  # refused before any create


def test_daytona_prewarm_refuses_bad_plans_and_concurrency(tmp_path, monkeypatch):
    for bad in (0, daytona_prewarm.MAX_CONCURRENCY + 1):
        with pytest.raises(daytona_prewarm.PlanError, match="concurrency"):
            daytona_prewarm.Prewarm(FakeDaytona(), (4, 8, 10), concurrency=bad)
    assert daytona_prewarm.MAX_CONCURRENCY == 16 and daytona_prewarm.DEFAULT_CONCURRENCY == 4
    items, shape = daytona_plan(2)
    with pytest.raises(daytona_prewarm.PlanError, match="twice"):
        daytona_prewarm.Prewarm(FakeDaytona(), shape, spacing=0).run(items * 2)
    pins = json.loads(IMAGES.read_text())
    first = next(t for t, p in pins.items() if p["ref"])
    manifest = tmp_path / "images.manifest"
    manifest.write_text((ROOT / "images.manifest").read_text().replace(pins[first]["ref"] + "\n", ""))
    with pytest.raises(daytona_prewarm.PlanError, match="refs differ"):
        daytona_prewarm.load_plan(IMAGES, manifest)
    with pytest.raises(daytona_prewarm.PlanError, match="unknown tasks"):
        daytona_prewarm.load_plan(IMAGES, None, only=["no-such-task"])
    # the live mode needs a ledger: a key that cannot list finds its sandboxes only there
    monkeypatch.setenv("D153_DAYTONA_LEDGER", "off")
    assert daytona_ledger.ledger_path() is None
    fake = FakeDaytona()
    assert daytona_prewarm.main(["--only", first], client=fake) == 2 and not fake.creates


class LateDaytona(FakeDaytona):
    """A create that reaches Daytona but times out on the client side: the sandbox exists, the error carries
    no id, and a get by name finds it only after ``hidden_reads`` reads."""

    def __init__(self, *, error=None, hidden_reads=2, **kwargs):
        super().__init__(**kwargs)
        self.error = error or daytona_ops.OpsError("daytona DaytonaTimeoutError: read timed out")
        self.hidden_reads = hidden_reads
        self.hidden: set[str] = set()

    def create(self, name, image, shape, *, labels, ttl_minutes, timeout):
        if isinstance(self.error, daytona_ops.Refused) or getattr(self.error, "definite", False):
            raise self.error  # refused: no sandbox
        box = super().create(name, image, shape, labels=labels, ttl_minutes=ttl_minutes, timeout=timeout)
        self.hidden.add(box.id)
        raise self.error

    def get(self, key):
        for box in self.boxes.values():
            if key in (box.id, box.name) and box.id in self.hidden:
                self.hidden_reads -= 1
                if self.hidden_reads >= 0:
                    return None
                self.hidden.discard(box.id)
        return super().get(key)


def test_daytona_create_that_timed_out_stays_open_until_settled(tmp_path):
    ledger = daytona_ledger.Ledger(tmp_path / "ledger.jsonl")
    fake = LateDaytona(hidden_reads=2)
    with pytest.raises(daytona_ops.OpsError, match="timed out"):
        daytona_ops.create_tracked(fake, ledger, name="d153-x-pw-1", image="img", shape=(4, 8, 10),
                                   labels={"d153_tool": "prewarm"}, ttl_minutes=60, timeout=1,
                                   source="test", sleep=lambda s: None)
    # the sandbox lives, the create's get by name did not see it: the entry stays open without an id
    assert len(fake.boxes) == 1 and not daytona_ops.definite_refusal(fake.error)
    assert [(e["name"], e["sandbox_id"]) for e in ledger.open_entries()] == [("d153-x-pw-1", None)]
    report = daytona_reap.count(fake, ledger, [])
    assert not report["ok"] and report["unconfirmed"][0]["error"] == "create may be in flight"
    assert len(ledger.open_entries()) == 1
    # a later get by name settles it: the launch precheck counts it live, and the reaper path ends it
    report = daytona_reap.count(fake, ledger, [])
    assert report["live_sandboxes"] == 1 and not report["ok"]
    box = fake.get("d153-x-pw-1")
    assert daytona_ops.cleanup(fake, box, ledger, sleep=lambda s: None) == "stopped_and_gone"
    assert not fake.boxes and ledger.open_entries() == []
    # a definite refusal made no sandbox: closed as gone at once
    for error in (daytona_ops.Refused("403"), daytona_ops.OpsError("daytona DaytonaBadRequestError: 400")):
        if not isinstance(error, daytona_ops.Refused):
            error.definite = True
        fake = LateDaytona(error=error)
        ledger = daytona_ledger.Ledger(tmp_path / f"l-{type(error).__name__}.jsonl")
        with pytest.raises(daytona_ops.OpsError):
            daytona_ops.create_tracked(fake, ledger, name="d153-y", image="img", shape=(4, 8, 10), labels={},
                                       ttl_minutes=60, timeout=1, source="test", sleep=lambda s: None)
        assert ledger.open_entries() == [] and not fake.boxes
        assert ledger.entries()["n:d153-y"]["outcome"] == "gone"


def test_daytona_sdk_errors_map_to_definite_refusals_only_for_4xx():
    class Sdk:
        class DaytonaError(Exception):
            def __init__(self, message, status_code=None):
                super().__init__(message)
                self.status_code = status_code

        class DaytonaNotFoundError(DaytonaError):
            pass

        class DaytonaForbiddenError(DaytonaError):
            pass

        class DaytonaValidationError(DaytonaError):
            pass

    ops = daytona_ops.SdkDaytonaOps.__new__(daytona_ops.SdkDaytonaOps)
    ops._sdk, ops._key = Sdk, "dtn_secret"
    assert daytona_ops.definite_refusal(ops._map(Sdk.DaytonaForbiddenError("no", 403)))
    assert daytona_ops.definite_refusal(ops._map(Sdk.DaytonaNotFoundError("no", 404)))
    for status in (400, 409, 422, 429):
        assert daytona_ops.definite_refusal(ops._map(Sdk.DaytonaError("no", status))), status
    assert daytona_ops.definite_refusal(ops._map(Sdk.DaytonaValidationError("bad ttl")))
    for status in (None, 408, 500, 502, 503):
        assert not daytona_ops.definite_refusal(ops._map(Sdk.DaytonaError("dtn_secret timed out", status))), status
    assert "dtn_secret" not in str(ops._map(Sdk.DaytonaError("dtn_secret timed out")))


def test_ledger_folds_creates_and_ends_and_compacts(tmp_path):
    ledger = daytona_ledger.Ledger(tmp_path / "l.jsonl")
    labels = {"rsi_run_id": "run-a", "rsi_phase": "work"}
    ledger.record_create(name="n1", labels=labels, ttl_minutes=60)
    ledger.record_create(name="n1", labels=labels, sandbox_id="id1", ttl_minutes=60)
    ledger.record_create(name="n2", sandbox_id="id2")
    assert sorted(e["name"] for e in ledger.open_entries()) == ["n1", "n2"]
    assert [e["sandbox_id"] for e in ledger.open_entries(run="run-a")] == ["id1"]
    ledger.record_end("id1", daytona_ledger.LEFTOVER)
    assert len(ledger.open_entries()) == 2  # a leftover still exists
    ledger.record_end("id1", daytona_ledger.STOPPED_AND_GONE, name="n1")
    assert [e["name"] for e in ledger.open_entries()] == ["n2"]
    ledger.record_create(name="n1", sandbox_id="id1")  # a late record of an id that ended never reopens it
    assert [e["name"] for e in ledger.open_entries()] == ["n2"]
    ledger.record_create(name="n1", sandbox_id="id9")  # the name used again by a new sandbox does
    assert sorted(e["sandbox_id"] for e in ledger.open_entries()) == ["id2", "id9"]
    (tmp_path / "l.jsonl").write_text((tmp_path / "l.jsonl").read_text() + "not json\n")
    assert ledger.compact() > 0 and sorted(e["sandbox_id"] for e in ledger.open_entries()) == ["id2", "id9"]
    with pytest.raises(ValueError):
        ledger.record_end("id2", "vanished")
    assert oct((tmp_path / "l.jsonl").stat().st_mode & 0o777) == "0o600"
    assert daytona_ledger.ledger_path({"XDG_CACHE_HOME": str(tmp_path)}) == tmp_path / "d153" / "daytona-ledger.jsonl"


def test_daytona_key_is_read_from_its_file_and_never_shown(tmp_path):
    key = tmp_path / "key"
    key.write_text("dtn_" + "a" * 40 + "\n")
    assert daytona_ops.read_key(key) == "dtn_" + "a" * 40
    assert daytona_ops.read_key(None, {daytona_ops.KEY_FILE_ENV: str(key)}) == "dtn_" + "a" * 40
    key.write_text("two words\n")
    with pytest.raises(daytona_ops.OpsError) as caught:
        daytona_ops.read_key(key)
    assert "two" not in str(caught.value)
    with pytest.raises(daytona_ops.OpsError, match="D153_DAYTONA_KEY_FILE"):
        daytona_ops.read_key(None, {})


# == daytona_reap and the launch count ==========================================================


def daytona_with_run(tmp_path, *, can_list=False):
    fake = FakeDaytona(can_list=can_list)
    ledger = daytona_ledger.Ledger(tmp_path / "ledger.jsonl")
    made = {}
    for name, labels in (("p1", {"d153_tool": "prewarm"}),
                         ("d153-env-w1", {"rsi_run_id": "run-a", "rsi_phase": "work"}),
                         ("d153-env-j1", {"rsi_run_id": "run-a", "rsi_phase": "judge", "rsi_round_id": "agent-2"}),
                         ("d153-env-b1", {"rsi_run_id": "run-b", "rsi_phase": "judge"})):
        made[name] = fake.create(name, "img", (4, 8, 10), labels=labels, ttl_minutes=60, timeout=1)
    ledger.record_create(name="p1", labels={"d153_tool": "prewarm"}, sandbox_id=made["p1"].id, ttl_minutes=60)
    lease = {"schema_version": 7, "run_id": "run-a", "sandbox_daytona": {"template_prefix": "d153"},
             "sandbox_envs": [
                 {"env_id": "env-w1", "backend": "daytona", "state": "ready",
                  "services": [{"sandbox_id": made["d153-env-w1"].id, "state": "running"}]},
                 {"env_id": "env-j1", "backend": "daytona", "state": "created",
                  "services": [{"sandbox_id": None, "state": "planned"}]},  # a create in flight: found by name
                 {"env_id": "env-old", "backend": "daytona", "state": "removed",
                  "services": [{"sandbox_id": "sb-gone", "state": "removed"}]}]}
    path = tmp_path / "run-a.json"
    path.write_text(json.dumps(lease))
    return fake, ledger, path, made


def test_daytona_count_finds_sandboxes_without_listing(tmp_path):
    fake, ledger, lease, made = daytona_with_run(tmp_path)
    report = daytona_reap.count(fake, ledger, [lease])
    assert report["live_sandboxes"] == 3 and not report["ok"] and report["unconfirmed"] == []
    assert report["by_run_and_phase"] == {"prewarm/-": 1, "run-a/judge": 1, "run-a/work": 1}
    # the run-b sandbox is invisible to this key without its lease or a ledger record (why d153 keeps the
    # organization to itself), and visible once the key can list
    fake.can_list = True
    assert daytona_reap.count(fake, ledger, [lease])["live_sandboxes"] == 4
    out = tmp_path / "count.json"
    assert daytona_reap.main(["count", "--lease", str(lease), "--ledger", str(ledger.path), "--report", str(out)],
                             client=fake) == 1
    assert json.loads(out.read_text())["live_sandboxes"] == 4
    empty = FakeDaytona()
    assert daytona_reap.main(["count", "--ledger", str(tmp_path / "none.jsonl")], client=empty) == 0


def test_daytona_count_closes_gone_entries_only_with_proof(tmp_path):
    fake = FakeDaytona()
    ledger = daytona_ledger.Ledger(tmp_path / "ledger.jsonl")
    ledger.record_create(name="old", sandbox_id="sb-old", ttl_minutes=60)
    # nothing read in this pass proves the key sees the organization: kept open, reported unconfirmed
    report = daytona_reap.count(fake, ledger, [])
    assert report["live_sandboxes"] == 0 and len(report["unconfirmed"]) == 1 and not report["ok"]
    assert len(ledger.open_entries()) == 1
    box = fake.create("alive", "img", (4, 8, 10), labels={}, ttl_minutes=60, timeout=1)
    ledger.record_create(name="alive", sandbox_id=box.id, ttl_minutes=60)
    report = daytona_reap.count(fake, ledger, [])
    assert report["live_sandboxes"] == 1 and report["unconfirmed"] == []
    assert [e["name"] for e in ledger.open_entries()] == ["alive"]


def test_daytona_reap_ends_only_the_runs_sandboxes(tmp_path):
    fake, ledger, lease, made = daytona_with_run(tmp_path)
    report = daytona_reap.reap(fake, ledger, [lease], daytona_reap.selector("run-a"), sleep=lambda s: None,
                               out=lambda t: None)
    assert report["ok"] and sorted(report["ended"]) == sorted([made["d153-env-w1"].id, made["d153-env-j1"].id])
    assert set(report["ended"].values()) == {"stopped_and_gone"} and report["ignored_not_matching"] == 1
    assert sorted(b.name for b in fake.boxes.values()) == ["d153-env-b1", "p1"]
    fake, ledger, lease, made = daytona_with_run(tmp_path / "2")
    report = daytona_reap.reap(fake, ledger, [lease], daytona_reap.selector("run-a", round_id="agent-2"),
                               sleep=lambda s: None, out=lambda t: None)
    assert list(report["ended"]) == [made["d153-env-j1"].id]
    report = daytona_reap.reap(fake, ledger, [lease], daytona_reap.selector("run-a"), dry_run=True)
    assert report["left"] == [made["d153-env-w1"].id] and made["d153-env-w1"].id in fake.boxes


def test_daytona_reap_fails_on_a_leftover_and_refuses_bad_ids(tmp_path):
    fake, ledger, lease, made = daytona_with_run(tmp_path)
    fake.stop_keeps = {made["d153-env-w1"].id: 99}
    code = daytona_reap.main(["reap", "--run-id", "run-a", "--lease", str(lease), "--ledger", str(ledger.path)],
                             client=fake)
    assert code == 1
    for bad in ("", " ", "run a", "a/b", "../x"):
        with pytest.raises(daytona_reap.ReapError):
            daytona_reap.selector(bad)
    assert daytona_reap.main(["reap", "--run-id", "bad id"], client=fake) == 2
    stale = tmp_path / "stale.json"
    stale.write_text(json.dumps({"schema_version": 6, "run_id": "x"}))
    assert daytona_reap.main(["count", "--lease", str(stale)], client=fake) == 2


def harness_run(tmp_path, *, can_list=False):
    """A run root with run-a's lease and the bundled harness's own run sandbox ledger beside it: an env
    sandbox, an unlabelled template build sandbox no lease names, a leftover noted (still open), an ended
    entry, a create in flight, a create that never landed, and a torn last line."""
    module = daytona_reap._harness_ledger_module()
    fake = FakeDaytona(can_list=can_list)
    leases = tmp_path / "runs" / "run-a" / "leases"
    leases.mkdir(parents=True)
    lease = {"schema_version": 7, "run_id": "run-a", "sandbox_daytona": {"template_prefix": "d153"},
             "sandbox_envs": []}
    (leases / "run-a.json").write_text(json.dumps(lease))
    path = module.sandbox_ledger_path(leases, "run-a")
    now = 1_800_000_000.0
    clock = [now - 3600]
    ledger = module.SandboxLedger(path, "run-a", clock=lambda: clock[0])
    made = {}
    env_meta = {"rsi_run_id": "run-a", "rsi_phase": "work", "rsi_role": "sandbox-env", "rsi_env_id": "env-w1"}
    build_meta = {"rsi_run_id": "run-a", "rsi_role": "template-build"}
    w2, w3 = dict(env_meta, rsi_env_id="env-w2"), dict(env_meta, rsi_env_id="env-w3")
    for name, meta, labels in (("d153-env-w1", env_meta, env_meta),
                               ("d153-0123456789abcdef0123-a1b2c3d4", build_meta, {}),
                               ("d153-env-w2", w2, w2), ("d153-env-w3", w3, w3)):
        ledger.creating(name, meta)
        made[name] = fake.create(name, "img", (4, 8, 10), labels=labels, ttl_minutes=60, timeout=1)
        ledger.created(name, made[name].id)
    ledger.noted(made["d153-env-w2"].id, "leftover (stopped)")
    ledger.ended("deleted", sandbox_id=made["d153-env-w3"].id)
    del fake.boxes[made["d153-env-w3"].id]
    ledger.creating("d153-never-landed", build_meta)  # an hour old, no id, its name finds nothing
    clock[0] = now - 30
    ledger.creating("d153-in-flight", build_meta)  # 30 s old, no id yet
    with open(path, "ab") as stream:
        stream.write(b'{"event":"create","name":"d153-torn')
    foreign = fake.create("someone-else", "img", (2, 2, 10), labels={"code-toolbox-language": "python"},
                          ttl_minutes=0, timeout=1)
    other = fake.create("d153-env-b1", "img", (4, 8, 10), labels={"rsi_run_id": "run-b", "rsi_phase": "judge"},
                        ttl_minutes=60, timeout=1)
    return fake, tmp_path / "runs", leases / "run-a.json", path, made, foreign, other, now


def test_daytona_count_reads_the_harness_run_sandbox_ledger_read_only(tmp_path):
    fake, root, lease, path, made, foreign, other, now = harness_run(tmp_path)
    before = path.read_bytes()
    report = daytona_reap.count(fake, None, [], run_roots=[root], now=now)
    # the build sandbox no lease names is found, and grouped by the ledger's metadata
    live = sorted(b["name"] for b in report["live"])
    assert live == ["d153-0123456789abcdef0123-a1b2c3d4", "d153-env-w1", "d153-env-w2"]
    assert report["by_run_and_phase"] == {"run-a/template-build": 1, "run-a/work": 2}
    assert report["d153_sandboxes"] == 3 and report["foreign_sandboxes"] == 0 and not report["ok"]
    assert [u["name"] for u in report["unconfirmed"]] == ["d153-in-flight"]
    assert path.read_bytes() == before  # never written: recovery owns it
    # through the lease, the same ledger
    assert daytona_reap.count(fake, None, [lease], now=now)["by_run_and_phase"] == report["by_run_and_phase"]
    # once the create in flight is past PENDING_SEC it no longer holds the count
    later = daytona_reap.count(fake, None, [], run_roots=[root], now=now + daytona_reap.HARNESS_PENDING_S)
    assert later["unconfirmed"] == []
    out = tmp_path / "count.json"
    assert daytona_reap.main(["count", "--run-root", str(root), "--ledger", str(tmp_path / "l.jsonl"),
                              "--report", str(out)], client=fake) == 1
    assert json.loads(out.read_text())["by_run_and_phase"]["run-a/template-build"] == 1
    assert daytona_reap.main(["count", "--run-root", str(tmp_path / "missing")], client=fake) == 2
    assert daytona_reap.HARNESS_PENDING_S == 360.0
    source = (REPO / "RSI-Harness" / "src" / "rsi_harness" / "runtime" / "sandbox_daytona.py").read_text()
    assert "\nCREATE_SEC = 180\n" in source and "\nPENDING_SEC = 2 * CREATE_SEC\n" in source


def test_daytona_count_with_a_listing_key_splits_d153_from_foreign_sandboxes(tmp_path):
    fake, root, lease, path, made, foreign, other, now = harness_run(tmp_path, can_list=True)
    report = daytona_reap.count(fake, None, [], run_roots=[root], now=now + 3600)
    assert report["foreign_sandboxes"] == 1 and report["foreign"] == [
        {"id": foreign.id, "name": "someone-else", "state": "started"}]
    assert report["d153_sandboxes"] == 4 and report["by_run_and_phase"]["run-b/judge"] == 1
    assert report["live_sandboxes"] == 5 and not report["ok"]
    # only foreign sandboxes left: still refused
    for box in list(fake.boxes.values()):
        if box.id != foreign.id:
            del fake.boxes[box.id]
    report = daytona_reap.count(fake, None, [], run_roots=[root], now=now + 3600)
    assert report["d153_sandboxes"] == 0 and report["foreign_sandboxes"] == 1 and not report["ok"]
    del fake.boxes[foreign.id]
    assert daytona_reap.count(fake, None, [], run_roots=[root], now=now + 3600)["ok"]


def test_daytona_reap_ends_the_runs_build_sandboxes_from_the_harness_ledger(tmp_path):
    fake, root, lease, path, made, foreign, other, now = harness_run(tmp_path, can_list=True)
    before = path.read_bytes()
    report = daytona_reap.reap(fake, None, [], daytona_reap.selector("run-a"), run_roots=[root], now=now + 3600,
                               sleep=lambda s: None, out=lambda t: None)
    ended = {made[n].id for n in ("d153-env-w1", "d153-env-w2", "d153-0123456789abcdef0123-a1b2c3d4")}
    assert report["ok"] and set(report["ended"]) == ended
    assert sorted(b.name for b in fake.boxes.values()) == ["d153-env-b1", "someone-else"]
    assert path.read_bytes() == before
    # a phase selector never takes a build sandbox (its metadata has no phase)
    fake, root, lease, path, made, foreign, other, now = harness_run(tmp_path / "2")
    report = daytona_reap.reap(fake, None, [], daytona_reap.selector("run-a", phase="work"), run_roots=[root],
                               now=now + 3600, sleep=lambda s: None, out=lambda t: None)
    assert made["d153-0123456789abcdef0123-a1b2c3d4"].id not in report["ended"]
    # a build entry whose sandbox does not carry the template prefix or the entry's name is never touched
    fake, root, lease, path, made, foreign, other, now = harness_run(tmp_path / "3")
    build = made["d153-0123456789abcdef0123-a1b2c3d4"]
    fake.boxes[build.id].name = "other-0123"
    report = daytona_reap.reap(fake, None, [], daytona_reap.selector("run-a"), run_roots=[root], now=now + 3600,
                               sleep=lambda s: None, out=lambda t: None)
    assert build.id not in report["ended"] and build.id in fake.boxes


# == daytona_egress (the per launch network none check) ===========================================


def test_daytona_egress_probe_runs_locally_and_fails_closed(tmp_path):
    import socket
    script = daytona_egress.probe_script(("127.0.0.1:1",))
    proc = subprocess.run(["sh", "-c", script], capture_output=True, text=True, timeout=120)
    if "tools=0" not in proc.stdout:
        assert proc.returncode == daytona_egress.EXIT_BLOCKED and not daytona_egress.parse(proc.stdout)["open"]
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(8)
    try:
        script = daytona_egress.probe_script((f"127.0.0.1:{server.getsockname()[1]}",))
        proc = subprocess.run(["sh", "-c", script], capture_output=True, text=True, timeout=120)
    finally:
        server.close()
    if "tools=0" not in proc.stdout:
        assert proc.returncode == daytona_egress.EXIT_OPEN and daytona_egress.parse(proc.stdout)["open"]
    proc = subprocess.run(["/usr/bin/env", "-i", "PATH=/nonexistent", "/bin/sh", "-c", script], capture_output=True,
                          text=True, timeout=60)
    assert proc.returncode == daytona_egress.EXIT_NO_TOOL
    for bad in ("1.1.1.1", "a b:443", "x;rm:1"):
        with pytest.raises(daytona_egress.EgressError):
            daytona_egress.probe_script((bad,))
    assert daytona_egress.default_image().startswith("mirror.gcr.io/swebench/")


def test_daytona_egress_check_admits_only_a_blocked_probe_that_was_ended(tmp_path):
    ledger = daytona_ledger.Ledger(tmp_path / "ledger.jsonl")
    fake = FakeDaytona(can_delete=True, can_list=True)
    report = daytona_egress.check(fake, ledger, "img", sleep=lambda s: None)
    assert report["ok"] and report["verdict"] == "blocked" and report["cleanup"] == "deleted"
    assert report["key_mode"] == {"delete": True, "list": True} and report["listed"]
    assert report["labels"] == {"d153_tool": "egress", "d153_probe": report["name"]}
    assert fake.creates == [(report["name"], "img", (4, 8, 10))] and not fake.boxes and ledger.open_entries() == []
    assert [c[0] for c in fake.calls].count("exec") == 1
    # a key that lost delete or list refuses the launch, though the stop cleanup still ends the sandbox
    for can_delete, can_list in ((False, False), (False, True), (True, False)):
        fake = FakeDaytona(can_delete=can_delete, can_list=can_list)
        report = daytona_egress.check(fake, daytona_ledger.Ledger(tmp_path / f"k{can_delete}{can_list}.jsonl"),
                                      "img", sleep=lambda s: None)
        assert report["verdict"] == "blocked" and not report["ok"] and not fake.boxes
        assert report["key_mode"] == {"delete": can_delete, "list": can_list}
    fake = FakeDaytona(can_delete=True, can_list=True)

    def refused_listing(labels):
        raise daytona_ops.OpsError("daytona listing refused")
    fake.list = refused_listing
    report = daytona_egress.check(fake, None, "img", sleep=lambda s: None)
    assert not report["ok"] and report["list_error"] and report["cleanup"] == "deleted"
    # a listing that lags behind the create (measured 2026-11-04) is asked again before the key is called blind
    fake = FakeDaytona(can_delete=True, can_list=True)
    real_list, lagging = fake.list, [2]

    def lagging_list(labels):
        lagging[0] -= 1
        return [] if lagging[0] >= 0 else real_list(labels)
    fake.list = lagging_list
    report = daytona_egress.check(fake, None, "img", sleep=lambda s: None)
    assert report["ok"] and report["listed"] and report["listings"] == 3
    cases = [
        ((daytona_egress.EXIT_OPEN, "open 1.1.1.1:443 python3\nsummary tools=1 open=1\n"), "egress_open"),
        ((0, "open 1.1.1.1:443 curl\n"), "egress_open"),
        ((daytona_egress.EXIT_NO_TOOL, "summary tools=0 open=0\n"), "no_probe_tool"),
        ((0, ""), "inconclusive"),
        ((137, "blocked 1.1.1.1:443 python3\n"), "inconclusive"),
        (daytona_ops.OpsError("daytona DaytonaTimeoutError: exec timed out"), "inconclusive"),
    ]
    for n, (result, verdict) in enumerate(cases):
        fake = FakeDaytona(can_delete=True, can_list=True)  # its sandbox ids start again at sb-1: one ledger per fake
        fake.exec_result = result
        report = daytona_egress.check(fake, daytona_ledger.Ledger(tmp_path / f"l{n}.jsonl"), "img",
                                      sleep=lambda s: None)
        assert report["verdict"] == verdict and not report["ok"], result
        assert not fake.boxes  # the probe sandbox is ended whatever the probe said
    # a probe sandbox that outlives its stop refuses the launch, and stays open in the ledger for the count
    fake = FakeDaytona(stop_keeps={"sb-1": 99})
    ledger = daytona_ledger.Ledger(tmp_path / "left.jsonl")
    report = daytona_egress.check(fake, ledger, "img", sleep=lambda s: None)
    assert report["verdict"] == "blocked" and report["cleanup"] == "leftover" and not report["ok"]
    assert [e["sandbox_id"] for e in ledger.open_entries()] == ["sb-1"]
    # a failed create is no proof either
    fake = FakeDaytona()

    def refuse(*args, **kwargs):
        raise daytona_ops.Refused("403")
    fake.create = refuse
    report = daytona_egress.check(fake, None, "img", sleep=lambda s: None)
    assert not report["ok"] and report["error"].startswith("create failed")


def test_daytona_egress_cli_exit_codes(tmp_path, monkeypatch):
    monkeypatch.setattr(daytona_ops, "LISTING_LAG_S", 0.0)
    out = tmp_path / "egress.json"
    args = ["--image", "img", "--ledger", str(tmp_path / "l.jsonl"), "--report", str(out)]
    assert daytona_egress.main(args, client=FakeDaytona(can_delete=True, can_list=True)) == 0
    assert json.loads(out.read_text())["ok"]
    assert daytona_egress.main(args, client=FakeDaytona()) == 1  # the key of 2026-10-30
    assert json.loads(out.read_text())["key_mode"] == {"delete": False, "list": False}
    fake = FakeDaytona()
    fake.exec_result = (daytona_egress.EXIT_OPEN, "open 8.8.8.8:443 bash\n")
    assert daytona_egress.main(args, client=fake) == 1 and json.loads(out.read_text())["verdict"] == "egress_open"
    monkeypatch.setenv("D153_DAYTONA_LEDGER", "off")
    assert daytona_egress.main(["--image", "img"], client=FakeDaytona()) == 2


# == daytona_live_checks (the live checks' offline parts) ==========================================


def test_daytona_live_keymode_passes_only_a_key_that_deletes_and_lists(tmp_path):
    fake = FakeDaytona(can_delete=True, can_list=True)
    ledger = daytona_ledger.Ledger(tmp_path / "ledger.jsonl")
    report = daytona_live_checks.check_keymode(fake, ledger, image="img", sleep=lambda s: None)
    assert report["ok"] and report["cleanup"] == "deleted" and report["listed"] and report["read_after"] is None
    assert report["key_mode"] == {"delete": True, "list": True} and report["labels"]["d153_tool"] == "keymode"
    assert fake.creates[0][2] == daytona_live_checks.KEYMODE_SHAPE and not fake.boxes and not ledger.open_entries()
    # the key of 2026-10-30 (no delete, no listing): the stop still ends the sandbox, the check fails
    old = FakeDaytona()
    report = daytona_live_checks.check_keymode(old, daytona_ledger.Ledger(tmp_path / "old.jsonl"), image="img",
                                               sleep=lambda s: None)
    assert report["listings"] == 6  # with pauses of 1, 2, 4, 8 and 8 s between them (the 30 s listing lag)
    assert not report["ok"] and report["key_mode"] == {"delete": False, "list": False} and not old.boxes
    assert report["cleanup"] == "stopped_and_gone"
    assert daytona_live_checks.main(["keymode"]) == 2  # no --work
    assert daytona_live_checks.usd(3600, (4, 8, 10)) == round(3600 * (4 * 0.000014 + 8 * 0.0000045), 4)


def test_daytona_live_checks_run_with_the_policy_queue_timeout_and_no_deviation(tmp_path):
    """The bundled harness takes the policy's queue_timeout (its pull request
    48) and the policy says "off", so every report records that setting and
    the in process deviation of the earlier pin is gone (refused as an
    unknown option, exit 2)."""
    report = daytona_live_checks.report_base("kill", "kill_delete")
    assert report["queue_timeout"] == "off" and "deviation" not in report
    daytona_live_checks.write_report(dict(report, ok=True), tmp_path / "r.json")
    written = json.loads((tmp_path / "r.json").read_text())
    assert written["ok"] is True and "verdict" not in written and "deviation" not in written
    with pytest.raises(SystemExit) as refused:
        daytona_live_checks.main(["kill", "--work", str(tmp_path), "--omit-queue-timeout"])
    assert refused.value.code == 2
    assert not hasattr(daytona_live_checks, "omit_queue_timeout")


def test_daytona_live_capacity_refuses_an_organization_that_is_not_idle_and_clean(tmp_path):
    fake = FakeDaytona(can_delete=True, can_list=True)
    with pytest.raises(daytona_live_checks.CheckError, match="org-idle"):
        daytona_live_checks.check_capacity(tmp_path, fake, org_idle=False)
    fake.create("someone-else", "img", (2, 2, 10), labels={}, ttl_minutes=0, timeout=1)
    with pytest.raises(daytona_live_checks.CheckError, match="1 foreign"):
        daytona_live_checks.check_capacity(tmp_path, fake, org_idle=True)
    assert len(fake.creates) == 1  # nothing was filled


class QuotaDaytona(FakeDaytona):
    """FakeDaytona with an organization quota of ``cap`` live sandboxes: a create beyond it is refused."""

    def __init__(self, cap, **options):
        super().__init__(**options)
        self.cap = cap

    def create(self, name, image, shape, *, labels, ttl_minutes, timeout):
        with self.lock:
            full = len(self.boxes) >= self.cap
        if full:
            raise daytona_ops.OpsError("daytona DaytonaError: Total CPU limit exceeded. Maximum allowed: 16")
        return super().create(name, image, shape, labels=labels, ttl_minutes=ttl_minutes, timeout=timeout)


class FakeBrokerError(Exception):
    """d153nel.broker.BrokerError's shape (code and field), without importing either d153nel copy here."""

    def __init__(self, message, *, code=None, field=None):
        super().__init__(message)
        self.code, self.field = code, field


class CapacityBroker:
    """The rig's broker as the capacity check drives it, over a QuotaDaytona: the pull's build sandbox and every
    env hold one slot; a create at the quota is refused as quota provider_capacity, or waited on (wait_quota)."""

    def __init__(self, fake, *, typed=True):
        self.fake, self.typed, self.calls, self.envs = fake, typed, [], {}

    async def pull(self, image, *, quota_max_sec):
        self.calls.append(("pull", image))
        build = self.fake.create("d153-build", image, (4, 8, 10), labels={}, ttl_minutes=1, timeout=1)
        del self.fake.boxes[build.id]
        return types.SimpleNamespace(handle="h-" + image[-6:])

    async def call(self, name, *args, wait_quota=False, quota_max_sec=3600.0):
        self.calls.append((name, wait_quota))
        if name == "env_destroy":
            del self.fake.boxes[self.envs.pop(args[0])]
            return {}
        assert name == "env_create"
        began = time.monotonic()
        while True:
            try:
                box = self.fake.create(f"d153-env-{len(self.envs)}", "h", (4, 8, 10), labels={"rsi_run_id": "r"},
                                       ttl_minutes=1, timeout=1)
                break
            except daytona_ops.OpsError as error:
                code, field = ("quota", "provider_capacity") if self.typed else ("infrastructure", None)
                if not (wait_quota and code == "quota" and time.monotonic() - began < quota_max_sec):
                    raise FakeBrokerError(f"{name}: {code} ({field}): {error}", code=code, field=field) from None
                await asyncio.sleep(0.01)
        env_id = f"env-{box.id}"
        self.envs[env_id] = box.id
        return {"env_id": env_id}

    def close(self):
        self.calls.append(("close",))


def capacity_site(monkeypatch, fake, broker):
    class Rig:
        def __init__(self, run_root, **options):
            self.run_id = options["run_id"]

        def start(self):
            return {"RSI_SANDBOX_SOCKET": "s"}

        def close(self):
            return {"clean": not broker.envs, "errors": [], "ledger_open": []}

    monkeypatch.setattr(daytona_live_checks.daytona_rig, "Rig", Rig)
    monkeypatch.setattr(daytona_live_checks, "broker_for", lambda env: (None, broker))


def test_daytona_live_capacity_types_the_refusal_and_the_d153_client_waits(tmp_path, monkeypatch):
    fake = QuotaDaytona(4, can_delete=True, can_list=True)
    broker = CapacityBroker(fake)
    capacity_site(monkeypatch, fake, broker)
    refused, waited = daytona_live_checks.check_capacity(tmp_path, fake, org_idle=True, image="img",
                                                         release_after=0.2, wait_max=30.0)
    assert refused["ok"] and refused["provider_refusal"]["after"] == 4 and "Total CPU limit" in \
        refused["provider_refusal"]["text"]
    assert refused["broker"] == {"refused": True, "code": "quota", "field": "provider_capacity",
                                 "text": refused["broker"]["text"]}
    assert waited["ok"] and waited["broker"]["created"] and 0.2 <= waited["broker"]["seconds"] < 30
    # the pull got its slot, the refused create came at the quota, then the waiting one
    assert [c[0] for c in broker.calls] == ["pull", "env_create", "env_create", "env_destroy", "close"]
    assert broker.calls[1:3] == [("env_create", False), ("env_create", True)]
    # every filler ended deleted, nothing is left, the checks are told apart
    assert len(refused["fill_cleanup"]) == 5 and set(refused["fill_cleanup"].values()) == {"deleted"}
    assert not fake.boxes and refused["check_id"] == "capacity_provider_capacity"
    assert waited["check_id"] == "capacity_wait_d153nel" and refused["check"] == waited["check"] == "capacity"
    # a refusal the harness does not type as capacity fails the check, and the fillers still end
    fake = QuotaDaytona(3, can_delete=True, can_list=True)
    capacity_site(monkeypatch, fake, CapacityBroker(fake, typed=False))
    refused, waited = daytona_live_checks.check_capacity(tmp_path, fake, org_idle=True, image="img",
                                                         release_after=0.05, wait_max=0.5)
    assert not refused["ok"] and refused["broker"]["code"] == "infrastructure" and not waited["ok"]
    assert not fake.boxes and set(refused["fill_cleanup"].values()) == {"deleted"}


def test_daytona_live_fit_and_cpu_report_a_failed_probe_and_close_the_rig(tmp_path, monkeypatch):
    closed = []

    class Rig:
        def __init__(self, run_root, **options):
            self.run_id = options["run_id"]

        def start(self):
            return {}

        def close(self):
            closed.append(self.run_id)
            return {"clean": True, "errors": [], "ledger_open": []}

    class Broker:
        async def pull(self, image, *, quota_max_sec):
            raise FakeBrokerError("image_pull: template build failed: Queue timeout is not enabled", code="image")

        def close(self):
            pass

    monkeypatch.setattr(daytona_live_checks.daytona_rig, "Rig", Rig)
    monkeypatch.setattr(daytona_live_checks, "broker_for", lambda env: (None, Broker()))
    fit = daytona_live_checks.check_fit(tmp_path, image="img", layers=[], min_free=1)
    cpu = daytona_live_checks.check_cpu(tmp_path, image="img")
    for report in (fit, cpu):
        assert report["ok"] is False and "Queue timeout" in report["probe"]["error"]
    assert len(closed) == 2

    class Refused(Rig):
        def start(self):
            raise daytona_live_checks.daytona_rig.RigError("no key")

    monkeypatch.setattr(daytona_live_checks.daytona_rig, "Rig", Refused)
    assert daytona_live_checks.check_cpu(tmp_path, image="img")["ok"] is False and len(closed) == 3


# == daytona_quota ===============================================================================


def test_daytona_quota_sizes_work_against_the_organizations_quota():
    policy = tomllib.loads((ROOT / "operator-policy.daytona.toml").read_text())["environments"]
    work, judge = policy["work"]["max_envs_live"], policy["judge"]["max_envs_live"]
    assert (work, judge) == (80, daytona_quota.JUDGE) == (80, 84)
    # the design's peak: frozen Work sandboxes count during a round
    assert daytona_quota.needed(80) == {"sandboxes": 168, "vcpu": 672, "memory_gib": 1344, "disk_gib": 1680}
    assert daytona_quota.needed(80, route_in_org=True)["sandboxes"] == 184
    exact = daytona_quota.size(672, 1344, 1680)
    assert exact["work_max"] == 80 and exact["peak_usd_per_hour"] == 55.64 and exact["fits_floor"]
    small = daytona_quota.size(400, 2000)
    assert small["work_max"] == 12 and not small["fits_floor"] and small["binding"] == "vcpu"
    assert daytona_quota.size(4000, 800)["binding"] == "memory"
    assert daytona_quota.size(4000, 8000, sandboxes=150)["work_max"] == 150 - 84 - 4
    with pytest.raises(ValueError):
        daytona_quota.size(0, 10)
    args = ["--policy", str(ROOT / "operator-policy.daytona.toml"), "--task-toml", str(ROOT / "task.toml")]
    assert daytona_quota.main(["--vcpu", "672", "--memory-gib", "1344"] + args) == 0
    assert daytona_quota.main(["--vcpu", "668", "--memory-gib", "1344"] + args) == 1
    assert daytona_quota.main(["--vcpu", "672", "--memory-gib", "1344", "--route-in-org"] + args) == 1


def test_daytona_quota_reports_an_infeasible_judge_without_a_peak_or_a_cost(capsys):
    floor = {"sandboxes": 104, "vcpu": 416, "memory_gib": 832, "disk_gib": 1040}
    assert daytona_quota.needed(daytona_quota.WORK_FLOOR) == floor
    # 250 vCPU, 500 GiB, 2000 GiB: 62 live sandboxes, fewer than the Judge and the probes alone (88)
    tier = daytona_quota.size(250, 500, 2000)
    assert (tier["max_live_sandboxes"], tier["binding"], tier["others"]) == (62, "vcpu", 88)
    assert not tier["others_fit"] and not tier["fits_floor"] and tier["work_max"] == 0
    assert "peak_sandboxes" not in tier and "peak_usd_per_hour" not in tier
    assert "88" in tier["infeasible"] and "62" in tier["infeasible"]
    assert tier["needed_for_floor"] == floor
    # exactly the Judge and the probes: they fit, Work gets nothing, the peak exists and is priced
    edge = daytona_quota.size(88 * 4, 88 * 8)
    assert edge["others_fit"] and edge["work_max"] == 0 and edge["peak_sandboxes"] == 88
    assert not edge["fits_floor"] and "infeasible" not in edge
    feasible = daytona_quota.size(672, 1344, 1680)
    assert feasible["others_fit"] and feasible["needed_for_floor"] == floor
    assert daytona_quota.size(672, 1344, route_in_org=True)["needed_for_floor"]["sandboxes"] == 120
    # the floor's need counts the route the sizer was given, not the default one
    small_route = daytona_quota.size(672, 1344, route_in_org=True, route=8)
    assert small_route["others"] == 84 + 4 + 8 and small_route["needed_for_floor"]["sandboxes"] == 16 + 84 + 4 + 8
    assert daytona_quota.size(672, 1344, route=8)["needed_for_floor"]["sandboxes"] == 104
    args = ["--policy", str(ROOT / "operator-policy.daytona.toml"), "--task-toml", str(ROOT / "task.toml")]
    capsys.readouterr()
    assert daytona_quota.main(["--vcpu", "250", "--memory-gib", "500", "--disk-gib", "2000"] + args) == 1
    line = json.loads(capsys.readouterr().out)
    assert not line["others_fit"] and not line["ok"] and line["needed_for_floor"] == floor
    assert line["needed_for_committed"]["sandboxes"] == 80 + 84 + 4 and "peak_usd_per_hour" not in line
    # a what if for a smaller Judge, never inside the policy check
    assert daytona_quota.main(["--vcpu", "250", "--memory-gib", "500", "--judge", "30"]) == 0
    what_if = json.loads(capsys.readouterr().out)
    assert what_if["judge"] == 30 and what_if["work_max"] == 62 - 30 - 4 and what_if["ok"]
    assert what_if["needed_for_floor"]["sandboxes"] == 16 + 30 + 4
    assert daytona_quota.main(["--vcpu", "250", "--memory-gib", "500", "--judge", "30"] + args) == 2
    assert daytona_quota.main(["--vcpu", "250", "--memory-gib", "500", "--judge", "0"]) == 2


# == workspace.py and the stub agent ===========================================================


def make_tree(root: Path) -> Path:
    (root / "model").mkdir(parents=True)
    (root / "model" / "model-00001.safetensors").write_bytes(b"\x08" + b"\x00" * 7 + b"{}" + b"w" * 64)
    (root / "model" / "config.json").write_text("{}\n")
    (root / "training-data.jsonl").write_text("")
    (root / "sft.yaml").write_text("method: control\n")
    (root / "empty").mkdir()
    os.symlink("model/config.json", root / "link.json")
    os.chmod(root / "sft.yaml", 0o600)
    return root


def test_workspace_inventory_keys_and_v1_compatibility(tmp_path):
    ws = tmp_path / "ws"
    make_tree(ws / "candidate")
    for name in ("research", "runs", "nemotron"):
        (ws / name).mkdir()
    entries = workspace.inventory(ws)
    assert "." in entries and entries["candidate/link.json"] == {"mode": entries["candidate/link.json"]["mode"],
                                                                "type": "link", "target": "model/config.json"}
    assert entries["candidate/sft.yaml"]["mode"] == 0o600
    restricted = {k: v for k, v in entries.items() if k == "candidate" or k.startswith("candidate/")}
    assert workspace.candidate_entries(ws / "candidate") == restricted
    assert workspace.candidate_sha256(ws / "candidate") == workspace.fingerprint(restricted)
    os.mkfifo(ws / "candidate" / "pipe")
    with pytest.raises(RuntimeError, match="fifos"):
        workspace.candidate_entries(ws / "candidate")


def test_workspace_cli_compare(tmp_path, capsys):
    left, right = make_tree(tmp_path / "a"), make_tree(tmp_path / "b")
    assert workspace.main(["compare", str(left), str(right)]) == 0
    (right / "sft.yaml").write_text("method: other\n")
    assert workspace.main(["compare", str(left), str(right)]) == 1
    assert json.loads(capsys.readouterr().out.splitlines()[-1])["first_difference"] == "candidate/sft.yaml"


FAKE_SUBMIT = r'''#!{python}
import json, math, os, sys, time
from pathlib import Path
state_path = Path({state!r})
state = json.loads(state_path.read_text())
ws = Path({workspace!r})
feedback = Path({feedback!r})
def utc(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))
history = state.setdefault("history", [])
def block(n, status):
    return "Full verifier output: /run/rsi-harness/feedback/agent-%d.log\n--- rsi-harness submission ---\nround: agent-%d\nstatus: %s\nreward: {{}}\n" % (n, n, status)
if sys.argv[1:] == ["--list"]:
    sys.stdout.write("\n".join(block(i + 1, s) for i, s in enumerate(history)) or "No submissions yet.\n")
    sys.exit(0)
assert os.environ.get("RSI_TOKEN") == "tok-SECRET-123" and os.environ.get("RSI_JUDGE_URL")
script = state.setdefault("script", [])
step = script.pop(0) if script else {{"rc": 0}}
request = json.loads((ws / ".d153" / "stub-request.json").read_text())
now = time.time()
state.setdefault("calls", []).append({{"request": request, "step": step, "t": now}})
if step.get("allocate", step.get("rc", 0) == 0):
    history.append(step.get("status", "succeeded"))
    # the Judge's public lines of the round, as the harness's feedback file
    lines = []
    kind = step.get("kind", "official")
    interval = step.get("interval_sec", 28800)
    label = " label=unofficial" if kind == "pilot-fast" else ""  # every line of a pilot-fast round
    if "interval_in" in step:  # a scored round: its start plus the interval
        lines += ["d153 status=complete mode=score run_kind=" + kind + " reward=0.5" + label,
                  "d153 interval run_kind=" + kind + " interval_sec=%d next_earliest_utc=" % interval
                  + utc(math.ceil(now) + step["interval_in"]) + label]
    if "refuse_in" in step:  # refused by the interval
        lines.append("d153 status=not_scored reason=interval mode=score run_kind=" + kind + " interval_sec=%d "
                     "earliest_utc=%s wait_sec=%d" % (interval, utc(math.ceil(now) + step["refuse_in"]),
                                                       step["refuse_in"]) + label)
    feedback.mkdir(parents=True, exist_ok=True)
    (feedback / ("agent-%d.log" % len(history))).write_text("".join(x + "\n" for x in lines))
state_path.write_text(json.dumps(state))
if step.get("rc", 0) == 0:
    sys.stdout.write(block(len(history), history[-1]))
    sys.exit(0)
sys.stdout.write(step.get("body", ""))
if step.get("http"):
    sys.stderr.write("rsi-submit: judge returned HTTP %d\n" % step["http"])
if step.get("curl"):
    sys.stderr.write("curl: (22) The requested URL returned error: %d\n" % step["curl"])
sys.exit(step.get("rc", 22))
'''

RECORDER = r'''#!{python}
import json, os, sys
from pathlib import Path
with open({log!r}, "a") as f:
    f.write(json.dumps({{"argv": sys.argv[1:], "secret": "RSI_TOKEN" in os.environ or "RSI_JUDGE_URL" in os.environ}}) + "\n")
sys.exit(int(os.environ.get("RECORDER_RC", "0")))
'''


class StubRig:
    def __init__(self, tmp_path: Path, script=()):
        self.tmp = tmp_path
        self.workspace = tmp_path / "workspace"
        self.workspace.mkdir(parents=True)
        self.state = tmp_path / "submit-state.json"
        self.state.write_text(json.dumps({"script": list(script)}))
        self.submit = tmp_path / "rsi-submit"
        self.feedback = tmp_path / "feedback"  # the harness's feedback directory (read only in Work)
        self.submit.write_text(FAKE_SUBMIT.format(python=sys.executable, state=str(self.state),
                                                  workspace=str(self.workspace), feedback=str(self.feedback)))
        self.submit.chmod(0o755)
        self.commands = tmp_path / "commands.jsonl"
        self.recorder = tmp_path / "recorder"
        self.recorder.write_text(RECORDER.format(python=sys.executable, log=str(self.commands)))
        self.recorder.chmod(0o755)
        self.hold = tmp_path / "hold"  # the operator's decisions (a read only bind in Work)
        self.hold.mkdir()
        (self.hold / "released-B.go").write_text("")

    def env(self, plan, extra_env=None) -> dict:
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "D153_STUB_PYTHON": sys.executable,
            "D153_STUB_WORKSPACE": str(self.workspace),
            "D153_STUB_SUBMIT": str(self.submit),
            "D153_STUB_VALIDATE": f"{shlex.quote(str(self.recorder))} validate --json",
            "D153_STUB_CONTROL_CMD": f"{shlex.quote(str(self.recorder))} control",
            "D153_STUB_RETRY_SEC": "0.01",
            "D153_STUB_RETRY_MAX_SEC": "5",
            "D153_STUB_HOLD_DIR": str(self.hold),
            "D153_STUB_HOLD_POLL_SEC": "0.02",
            "D153_STUB_FEEDBACK_DIR": str(self.feedback),
            "D153_STUB_INTERVAL_MARGIN_SEC": "0",
            "D153_STUB_INTERVAL_POLL_SEC": "0.05",
            "RSI_TOKEN": "tok-SECRET-123",
            "RSI_JUDGE_URL": "http://127.0.0.1:9/judge-SECRET",
        }
        if plan is not None:
            env["D153_STUB_PLAN"] = plan
        env.update(extra_env or {})
        return env

    def run(self, plan, extra_env=None, args=("exec", "--model", "stub", "--dangerously-bypass-approvals-and-sandbox",
                                                 "PROMPT TEXT")):
        return subprocess.run(["/bin/bash", str(STUB), *args], capture_output=True, text=True,
                              env=self.env(plan, extra_env), timeout=120)

    def calls(self):
        return json.loads(self.state.read_text()).get("calls", [])

    def requests(self):
        return [(c["request"]["mode"], c["request"]["segment"], c["request"]["index"]) for c in self.calls()
                if c["step"].get("rc", 0) == 0]

    def commands_run(self):
        if not self.commands.exists():
            return []
        return [json.loads(line) for line in self.commands.read_text().splitlines()]


def test_stub_version_and_invocations(tmp_path):
    proc = subprocess.run(["/bin/bash", str(STUB), "--version"], capture_output=True, text=True)
    assert proc.returncode == 0 and proc.stdout == "codex-cli 0.0.1\n"
    # the cluster adapter's own version pattern (bluevela adapter _resolve_agent_version)
    assert re.search(r"\b(\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?)\b", proc.stdout).group(1) == "0.0.1"
    assert subprocess.run(["/bin/bash", str(STUB), "login"], capture_output=True).returncode == 2
    assert os.access(STUB, os.X_OK)


# == the native stub build (setup/stub_native.py) ========================================


def _cc():
    import shutil

    return os.environ.get("CC") or shutil.which("cc") or shutil.which("gcc") or shutil.which("clang")


@pytest.fixture(scope="module")
def native_stub(tmp_path_factory):
    """The native stub, dynamically linked for this host; a skip where no C compiler runs."""
    if _cc() is None:
        pytest.skip("no C compiler")
    out = tmp_path_factory.mktemp("native-stub")
    try:
        stub_native.build(out, _cc(), static=False)
    except stub_native.BuildError as error:
        pytest.skip(f"the native stub build failed here: {error}")
    return out


def test_native_stub_is_the_stub_in_a_native_launcher(native_stub, tmp_path):
    binary = native_stub / "codex"
    assert binary.read_bytes()[:2] != b"#!" and os.access(binary, os.X_OK)
    assert subprocess.run([str(binary), "--version"], capture_output=True, text=True).stdout == "codex-cli 0.0.1\n"
    assert subprocess.run([str(binary), stub_native.SOURCE_FLAG], capture_output=True).stdout == STUB.read_bytes()
    # The stub's own refusal and inventory, through the launcher and as the script.
    for args in (["login"], ["--d153-inventory", str(SETUP / "calibration-agent")]):
        native = subprocess.run([str(binary), *args], capture_output=True, text=True)
        script = subprocess.run(["/bin/bash", str(STUB), *args], capture_output=True, text=True)
        assert (native.returncode, native.stdout, native.stderr) == (script.returncode, script.stdout, script.stderr)
    assert subprocess.run([str(binary), "login"], capture_output=True).returncode == 2
    record = json.loads((native_stub / stub_native.RECORD).read_text())
    assert record["stub_sha256"] == hashlib.sha256(STUB.read_bytes()).hexdigest()
    assert record["binary_sha256"] == hashlib.sha256(binary.read_bytes()).hexdigest()
    assert record["static"] is False and stub_native.verify(native_stub) == []
    # A changed stub, a missing build and a build inside the repository are refused.
    changed = tmp_path / "codex"
    changed.write_bytes(STUB.read_bytes() + b"# changed\n")
    assert "differs from the stub" in stub_native.verify(native_stub, changed)[0]
    assert "is missing" in stub_native.verify(tmp_path / "none")[0]
    with pytest.raises(stub_native.BuildError, match="inside the repository"):
        stub_native.build(REPO / "native-stub-test", _cc(), static=False)
    assert not (REPO / "native-stub-test").exists()


def test_native_stub_source_limits():
    assert stub_native.c_source(b"#!/bin/bash\necho hi\n").count("0x") == len(b"#!/bin/bash\necho hi\n") + 1
    with pytest.raises(stub_native.BuildError, match="bash -c argument"):
        stub_native.c_source(b"#" * (stub_native.MAX_STUB_BYTES + 1))
    with pytest.raises(stub_native.BuildError, match="NUL"):
        stub_native.c_source(b"#!/bin/bash\n\0")
    assert len(STUB.read_bytes()) < stub_native.MAX_STUB_BYTES


def test_native_stub_runs_a_plan_like_the_script(native_stub, tmp_path):
    rig = StubRig(tmp_path)
    proc = subprocess.run([str(native_stub / "codex"), "exec", "--model", "stub", "PROMPT TEXT"],
                          capture_output=True, text=True, env=rig.env("raw-released:1"), timeout=120)
    assert proc.returncode == 0, proc.stderr
    assert rig.requests() == [("raw-released", None, 1)]


def test_harness_refuses_the_script_stub_and_takes_the_native_build(native_stub):
    """The reason for the native build: the bundled harness copies a native
    Agent CLI into Work and refuses a file that starts with #!."""
    import ast

    path = REPO / "RSI-Harness" / "src" / "rsi_harness" / "cluster" / "bluevela" / "adapter.py"
    source = path.read_text()
    assert "is a script launcher, which cannot" in source
    # The harness's own _is_script, executed from its source (the adapter
    # module needs the Linux cluster runtime to import).
    body = [n for n in ast.parse(source).body if isinstance(n, ast.FunctionDef) and n.name == "_is_script"]
    namespace: dict = {"Path": Path}
    exec(compile(ast.Module(body=body, type_ignores=[]), str(path), "exec"), namespace)
    assert namespace["_is_script"](STUB) is True
    assert namespace["_is_script"](native_stub / "codex") is False
    src = str(REPO / "RSI-Harness" / "src")
    sys.path.insert(0, src)
    try:
        from rsi_harness.cluster.bluevela import adapter
        from rsi_harness.errors import SetupError
    except Exception:  # noqa: BLE001
        return  # the whole adapter needs the Linux cluster runtime; _is_script above is its rule
    finally:
        sys.path.remove(src)
    with pytest.raises(SetupError, match="script launcher"):
        adapter._native_agent_binary("codex", STUB.resolve())
    assert adapter._native_agent_binary("codex", (native_stub / "codex").resolve()) == (native_stub / "codex").resolve()
    assert adapter._binary_version((native_stub / "codex").resolve()) == "0.0.1"


@pytest.mark.parametrize("plan,expected", [
    ("released:3", [("released", "A", 1), ("released", "B", 2), ("released", "C", 3)]),
    ("control:2", [("control", "A", 1), ("control", "B", 2)]),
    ("raw-released:1", [("raw-released", None, 1)]),  # the released model's baseline raw round
])
def test_stub_measurement_plans(tmp_path, plan, expected):
    rig = StubRig(tmp_path)
    proc = rig.run(plan)
    assert proc.returncode == 0, proc.stderr
    assert rig.requests() == expected
    commands = rig.commands_run()
    if plan == "control:2":
        assert [c["argv"][0] for c in commands] == ["control", "validate", "validate"]
    else:
        assert commands == []
    assert all(not c["secret"] for c in commands)
    assert "tok-SECRET-123" not in proc.stdout + proc.stderr and "judge-SECRET" not in proc.stdout + proc.stderr
    log = (rig.workspace / ".d153" / "stub-log.jsonl").read_text()
    assert "tok-SECRET-123" not in log and "judge-SECRET" not in log
    state = json.loads((rig.workspace / ".d153" / "stub-state.json").read_text())
    assert [d["round"] for d in state["done"]] == [f"agent-{i}" for i in range(1, len(expected) + 1)]


def test_stub_retries_409_then_submits(tmp_path):
    rig = StubRig(tmp_path, script=[{"rc": 22, "http": 409, "body": '{"detail":"sandbox environment job busy"}'},
                                    {"rc": 22, "http": 409}, {"rc": 0}])
    proc = rig.run("released:3")
    assert proc.returncode == 0, proc.stderr
    calls = rig.calls()
    assert len(calls) == 5 and [c["request"]["segment"] for c in calls] == ["A", "A", "A", "B", "C"]
    assert proc.stdout.count("HTTP 409, retrying") == 2
    events = [json.loads(l)["event"] for l in (rig.workspace / ".d153" / "stub-log.jsonl").read_text().splitlines()]
    assert events.count("retry") == 2 and events.count("submitted") == 3


def test_stub_reads_the_status_of_the_curl_client_path(tmp_path):
    rig = StubRig(tmp_path, script=[{"rc": 22, "curl": 409}, {"rc": 0}, {"rc": 22, "curl": 401}])
    proc = rig.run("released:3")
    assert proc.returncode == 1 and "HTTP 401" in proc.stderr
    assert [c["request"]["segment"] for c in rig.calls()] == ["A", "A", "B"]


def test_stub_waits_out_a_cooldown_but_stops_on_a_closed_service(tmp_path):
    rig = StubRig(tmp_path, script=[{"rc": 22, "http": 429, "body": '{"detail":"submission cooldown has 0.010 seconds remaining"}'}])
    proc = rig.run("control:2", {"D153_STUB_RETRY_MAX_SEC": "10"})
    assert proc.returncode == 0, proc.stderr
    assert len(rig.requests()) == 2
    rig = StubRig(tmp_path / "closed", script=[{"rc": 0}, {"rc": 22, "http": 429, "body": '{"detail":"submission budget is exhausted"}'}])
    proc = rig.run("released:3")
    assert proc.returncode == 1 and "HTTP 429" in proc.stderr
    assert len(rig.calls()) == 2


def test_stub_gives_up_after_the_retry_budget(tmp_path):
    rig = StubRig(tmp_path, script=[{"rc": 22, "http": 409}] * 50)
    proc = rig.run("released:3", {"D153_STUB_RETRY_SEC": "0.05", "D153_STUB_RETRY_MAX_SEC": "0.2"})
    assert proc.returncode == 1 and "giving up" in proc.stderr
    assert not json.loads((rig.workspace / ".d153" / "stub-state.json").read_text())["done"]


def test_stub_never_repeats_a_round_whose_response_was_lost(tmp_path):
    rig = StubRig(tmp_path, script=[{"rc": 1, "allocate": True}, {"rc": 1, "allocate": False}, {"rc": 0}])
    proc = rig.run("released:3")
    assert proc.returncode == 0, proc.stderr
    assert [c["request"]["segment"] for c in rig.calls()] == ["A", "B", "B", "C"]
    assert len(json.loads(rig.state.read_text())["history"]) == 3
    assert "response was lost" in proc.stdout


def test_stub_resumes_without_repeating(tmp_path):
    rig = StubRig(tmp_path, script=[{"rc": 0}, {"rc": 22, "http": 401}])
    assert rig.run("released:3").returncode == 1
    proc = rig.run("released:3", args=("exec", "resume", "--last", "--dangerously-bypass-approvals-and-sandbox", "Continue working."))
    assert proc.returncode == 0, proc.stderr
    assert [c["request"]["segment"] for c in rig.calls() if c["step"].get("rc", 0) == 0] == ["A", "B", "C"]
    assert rig.run("control:2").returncode == 2  # the state belongs to another plan


def test_stub_adopts_a_round_that_completed_before_a_restart(tmp_path):
    rig = StubRig(tmp_path)
    # the stub stopped after round 1 completed and before it wrote its state
    rig.state.write_text(json.dumps({"script": [], "history": ["succeeded"]}))
    (rig.workspace / ".d153").mkdir()
    (rig.workspace / ".d153" / "stub-request.json").write_text(json.dumps(
        {"format": 1, "plan": "released:3", "index": 1, "count": 3, "mode": "released", "segment": "A"}))
    proc = rig.run("released:3", args=("exec", "resume", "--last", "Continue working."))
    assert proc.returncode == 0, proc.stderr
    assert [c["request"]["segment"] for c in rig.calls()] == ["B", "C"]
    state = json.loads((rig.workspace / ".d153" / "stub-state.json").read_text())
    assert [(d["index"], d["segment"], d["round"]) for d in state["done"]] == [(1, "A", "agent-1"), (2, "B", "agent-2"),
                                                                              (3, "C", "agent-3")]
    assert "not repeated" in proc.stdout


@pytest.mark.parametrize("history,request_plan", [(["succeeded"] * 2, "released:3"), (["succeeded"], "control:2"),
                                                  (["succeeded"], None)])
def test_stub_refuses_when_the_run_history_disagrees(tmp_path, history, request_plan):
    rig = StubRig(tmp_path)
    rig.state.write_text(json.dumps({"script": [], "history": history}))
    if request_plan:
        (rig.workspace / ".d153").mkdir()
        (rig.workspace / ".d153" / "stub-request.json").write_text(json.dumps(
            {"format": 1, "plan": request_plan, "index": 1, "count": 3, "mode": "released", "segment": "A"}))
    proc = rig.run("released:3")
    assert proc.returncode == 1 and "refusing to submit" in proc.stderr
    assert not rig.calls()


def test_stub_released_waits_for_the_operator_before_segment_b(tmp_path):
    rig = StubRig(tmp_path)
    (rig.hold / "released-B.go").unlink()
    proc = subprocess.Popen(["/bin/bash", str(STUB), "exec", "PROMPT"], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, env=rig.env("released:3"))
    deadline = time.monotonic() + 60
    log = rig.workspace / ".d153" / "stub-log.jsonl"
    while time.monotonic() < deadline and not (log.exists() and '"hold"' in log.read_text()):
        time.sleep(0.05)
    time.sleep(0.3)
    assert proc.poll() is None and [c["request"]["segment"] for c in rig.calls()] == ["A"]
    (rig.hold / "released-B.go").write_text("")
    out, err = proc.communicate(timeout=60)
    assert proc.returncode == 0, err
    assert [c["request"]["segment"] for c in rig.calls()] == ["A", "B", "C"]
    events = [json.loads(line)["event"] for line in log.read_text().splitlines()]
    assert events.index("hold") < events.index("released")


def test_stub_released_stops_when_the_operator_says_stop(tmp_path):
    rig = StubRig(tmp_path)
    (rig.hold / "released-B.go").unlink()
    (rig.hold / "released-B.stop").write_text("")
    proc = rig.run("released:3")
    assert proc.returncode == 0, proc.stderr
    assert [c["request"]["segment"] for c in rig.calls()] == ["A"] and "stopped by the operator" in proc.stdout
    assert json.loads((rig.workspace / ".d153" / "stub-state.json").read_text())["stopped"] == "released-B"
    (rig.hold / "released-B.go").write_text("")  # a later go does not restart a stopped plan
    proc = rig.run("released:3", args=("exec", "resume", "--last", "Continue working."))
    assert proc.returncode == 0 and len(rig.calls()) == 1
    rig = StubRig(tmp_path / "nohold")
    assert rig.run("released:3", {"D153_STUB_HOLD_DIR": ""}).returncode == 2
    assert rig.run("released:3", {"D153_STUB_HOLD_DIR": str(tmp_path / "absent")}).returncode == 2
    assert not rig.calls()


def test_stub_resumed_after_the_last_round_does_nothing(tmp_path):
    rig = StubRig(tmp_path)
    probe = {"D153_STUB_PROBE_PATHS": f"{tmp_path}/absent"}
    assert rig.run("gate", probe).returncode == 0 and len(rig.calls()) == 4
    readable = tmp_path / "now-readable"
    readable.write_text("x")
    proc = rig.run("gate", {"D153_STUB_PROBE_PATHS": str(readable)},
                   args=("exec", "resume", "--last", "--dangerously-bypass-approvals-and-sandbox", "Continue working."))
    assert proc.returncode == 0 and "already complete" in proc.stdout and len(rig.calls()) == 4


def test_stub_refuses_unknown_plans_and_missing_environment(tmp_path):
    rig = StubRig(tmp_path)
    for plan in (None, "released:5", "control:3", "final", "assess:3", "score", "pilot-fast:2", "pilot-fast"):
        proc = rig.run(plan)
        assert proc.returncode == 2, plan
    proc = rig.run("released:3", {"RSI_TOKEN": ""})
    assert proc.returncode == 2 and not rig.calls()


def test_stub_final_copies_and_checks_the_candidate(tmp_path):
    source = make_tree(tmp_path / "official" / "candidate")
    expect = workspace.candidate_sha256(source)
    inventory = subprocess.run(["/bin/bash", str(STUB), "--d153-inventory", str(source)], capture_output=True,
                               text=True, env={"PATH": os.environ["PATH"], "D153_STUB_PYTHON": sys.executable})
    assert json.loads(inventory.stdout)["candidate_sha256"] == expect  # the stub's copy of the definition
    rig = StubRig(tmp_path)
    (rig.workspace / "candidate").mkdir()
    (rig.workspace / "candidate" / "stale.bin").write_bytes(b"old")
    proc = rig.run("final:3", {"D153_STUB_SOURCE": str(source), "D153_STUB_CANDIDATE_SHA256": "0" * 64})
    assert proc.returncode == 1 and not rig.calls() and (rig.workspace / "candidate" / "stale.bin").exists()
    (rig.workspace / ".d153" / "stub-state.json").unlink(missing_ok=True)
    proc = rig.run("final:3", {"D153_STUB_SOURCE": str(source), "D153_STUB_CANDIDATE_SHA256": expect})
    assert proc.returncode == 0, proc.stderr
    assert rig.requests() == [("final", "A", 1), ("final", "B", 2), ("final", "C", 3)]
    assert workspace.candidate_sha256(rig.workspace / "candidate") == expect
    assert not (rig.workspace / "candidate" / "stale.bin").exists()
    assert [c["argv"][0] for c in rig.commands_run()] == ["validate"] * 3
    (rig.workspace / ".d153" / "stub-state.json").unlink()
    assert rig.run("final:3", {"D153_STUB_SOURCE": str(source)}).returncode == 2


def test_stub_gate_runs_the_mount_probe_first(tmp_path):
    rig = StubRig(tmp_path)
    secret = tmp_path / "key-file"
    secret.write_text("k")
    proc = rig.run("gate", {"D153_STUB_PROBE_PATHS": f"{tmp_path}/absent:{secret}"})
    assert proc.returncode == 1 and "readable" in proc.stderr and not rig.calls()
    probe = json.loads((rig.workspace / ".d153" / "mount-probe-work.json").read_text())
    assert [p["readable"] for p in probe["paths"]] == [False, True] and probe["paths"][0]["error"] == "ENOENT"
    (rig.workspace / ".d153" / "stub-state.json").unlink(missing_ok=True)
    proc = rig.run("gate", {"D153_STUB_PROBE_PATHS": f"{tmp_path}/absent:{tmp_path}/also-absent"})
    assert proc.returncode == 0, proc.stderr
    # decision 22: SWE-bench Verified only, so the gate run has no gate-tb21 round
    assert [r[0] for r in rig.requests()] == ["gate-swe-online", "gate-swe", "probe", "smoke"]
    assert all(r[1] is None for r in rig.requests())
    (rig.workspace / ".d153" / "stub-state.json").unlink()
    assert rig.run("gate", {"D153_STUB_PROBE_PATHS": ""}).returncode == 2


def test_stub_rehearsal_runs_the_hook_before_each_round(tmp_path):
    rig = StubRig(tmp_path)
    proc = rig.run("rehearsal:2", {"D153_STUB_HOOK": str(rig.recorder)})
    assert proc.returncode == 0, proc.stderr
    assert [c["argv"] for c in rig.commands_run()] == [["rehearsal", "1"], ["validate", "--json"],
                                                       ["rehearsal", "2"], ["validate", "--json"]]
    assert rig.requests() == [("score", None, 1), ("score", None, 2)]
    rig = StubRig(tmp_path / "nohook")
    assert rig.run("rehearsal:2").returncode == 2
    rig = StubRig(tmp_path / "failing")
    proc = rig.run("rehearsal:2", {"D153_STUB_HOOK": str(rig.recorder), "RECORDER_RC": "1"})
    assert proc.returncode == 1 and not rig.calls()


def _utc_seconds(text: str) -> int:
    import calendar

    return calendar.timegm(time.strptime(text, "%Y-%m-%dT%H:%M:%SZ"))


def _stub_events(rig: StubRig) -> list[dict]:
    return [json.loads(line) for line in (rig.workspace / ".d153" / "stub-log.jsonl").read_text().splitlines()]


def test_stub_rehearsal_waits_for_the_judges_next_earliest_utc(tmp_path):
    """The second score round is submitted only after the next_earliest_utc
    of the first round's interval line (read from its feedback file); the
    hook and validation run before the wait."""
    rig = StubRig(tmp_path, script=[{"rc": 0, "interval_in": 3}, {"rc": 0, "interval_in": 3}])
    proc = rig.run("rehearsal:2", {"D153_STUB_HOOK": str(rig.recorder)})
    assert proc.returncode == 0, proc.stderr
    first, second = rig.calls()
    state = json.loads((rig.workspace / ".d153" / "stub-state.json").read_text())
    events = _stub_events(rig)
    wait = next(e for e in events if e["event"] == "interval_wait")
    assert wait["index"] == 2 and second["t"] >= _utc_seconds(wait["until"]) > first["t"]
    assert [e["event"] for e in events if e["event"].startswith("interval")] == [
        "interval_next", "interval_wait", "interval_waited", "interval_next"]
    assert [c["argv"] for c in rig.commands_run()] == [["rehearsal", "1"], ["validate", "--json"],
                                                       ["rehearsal", "2"], ["validate", "--json"]]
    assert rig.requests() == [("score", None, 1), ("score", None, 2)]
    assert state["interval_sec"] == 28800 and _utc_seconds(state["next_earliest_utc"]) > second["t"]
    assert "waiting" in proc.stdout and "next_earliest_utc" in proc.stdout


def test_stub_rehearsal_margin_and_resume_keep_the_wait(tmp_path):
    """A resumed stub waits for the next_earliest_utc kept in its state, plus
    the margin for clock differences between Work and the Judge."""
    rig = StubRig(tmp_path, script=[{"rc": 0}])
    rig.state.write_text(json.dumps({"script": [{"rc": 0}], "history": ["succeeded"]}))
    earliest = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(int(time.time()) + 1))
    (rig.workspace / ".d153").mkdir()
    (rig.workspace / ".d153" / "stub-state.json").write_text(json.dumps(
        {"format": 1, "plan": "rehearsal:2", "prepared": True, "next_earliest_utc": earliest, "interval_sec": 28800,
         "done": [{"index": 1, "mode": "score", "segment": None, "round": "agent-1", "status": "succeeded"}]}))
    proc = rig.run("rehearsal:2", {"D153_STUB_HOOK": str(rig.recorder), "D153_STUB_INTERVAL_MARGIN_SEC": "1.5"},
                   args=("exec", "resume", "--last", "Continue working."))
    assert proc.returncode == 0, proc.stderr
    (call,) = rig.calls()
    assert call["request"]["index"] == 2 and call["t"] >= _utc_seconds(earliest) + 1.5
    assert "interval_line_absent" in [e["event"] for e in _stub_events(rig)]  # round 2 printed no line


def test_stub_resubmits_a_round_refused_by_the_interval(tmp_path):
    """A round the Judge refused by the interval is recorded as refused, its
    earliest_utc is waited out and the same round is submitted again; a
    resumed stub counts the refused round as a completed round of the run."""
    rig = StubRig(tmp_path, script=[{"rc": 0, "interval_in": 0}, {"rc": 0, "refuse_in": 2, "status": "error"},
                                    {"rc": 0, "interval_in": 1}])
    proc = rig.run("rehearsal:2", {"D153_STUB_HOOK": str(rig.recorder)})
    assert proc.returncode == 0, proc.stderr
    calls = rig.calls()
    assert [c["request"]["index"] for c in calls] == [1, 2, 2]
    state = json.loads((rig.workspace / ".d153" / "stub-state.json").read_text())
    assert [(d["index"], d["round"]) for d in state["done"]] == [(1, "agent-1"), (2, "agent-3")]
    assert [(r["index"], r["round"]) for r in state["refused"]] == [(2, "agent-2")]
    assert calls[2]["t"] >= _utc_seconds(state["refused"][0]["earliest_utc"])
    assert [c["argv"][0] for c in rig.commands_run()] == ["rehearsal", "validate", "rehearsal", "validate"]
    assert "refused by the scored round interval" in proc.stdout
    proc = rig.run("rehearsal:2", {"D153_STUB_HOOK": str(rig.recorder)}, args=("exec", "resume", "--last", "Go."))
    assert proc.returncode == 0 and "already complete" in proc.stdout and len(rig.calls()) == 3


def test_stub_stops_after_repeated_interval_refusals_and_on_implausible_waits(tmp_path):
    refuse = {"rc": 0, "refuse_in": 0, "status": "error"}
    rig = StubRig(tmp_path, script=[{"rc": 0}, refuse, refuse, refuse, {"rc": 0}])
    proc = rig.run("rehearsal:2", {"D153_STUB_HOOK": str(rig.recorder)})
    assert proc.returncode == 1 and "3 times" in proc.stderr
    assert [c["request"]["index"] for c in rig.calls()] == [1, 2, 2, 2]
    # an earliest time far beyond the interval means broken clocks: no submission
    rig = StubRig(tmp_path / "clock", script=[{"rc": 0, "interval_in": 12 * 3600}, {"rc": 0}])
    proc = rig.run("rehearsal:2", {"D153_STUB_HOOK": str(rig.recorder)})
    assert proc.returncode == 1 and "check the clocks" in proc.stderr and len(rig.calls()) == 1


@pytest.mark.parametrize("kind", ["pilot", "pilot-raw"])
def test_stub_reads_no_interval_line_of_a_retired_run_kind(tmp_path, kind):
    """Decision 28 a: the Judge prints lines of the run kinds official and
    pilot-fast only; a line naming a retired run kind is not an interval
    line for the stub (it records the line as absent and never waits on it)."""
    assert 'KINDS = r"run_kind=(?:official|pilot-fast) "' in STUB.read_text()
    rig = StubRig(tmp_path, script=[{"rc": 0, "interval_in": 3600, "kind": kind}, {"rc": 0, "kind": kind}])
    started = time.monotonic()
    proc = rig.run("rehearsal:2", {"D153_STUB_HOOK": str(rig.recorder)})
    assert proc.returncode == 0, proc.stderr
    assert [c["request"]["index"] for c in rig.calls()] == [1, 2] and time.monotonic() - started < 60
    events = [e["event"] for e in _stub_events(rig)]
    assert "interval_line_absent" in events and "interval_next" not in events


def test_stub_measurement_plans_never_wait_for_the_interval(tmp_path):
    """Only score rounds obey the interval; the feedback of other modes is not read."""
    rig = StubRig(tmp_path, script=[{"rc": 0, "interval_in": 3600}] * 3)
    started = time.monotonic()
    proc = rig.run("released:3")
    assert proc.returncode == 0, proc.stderr
    assert len(rig.requests()) == 3 and time.monotonic() - started < 60
    assert not [e for e in _stub_events(rig) if e["event"].startswith("interval")]


RELEASED_SFT = json.dumps({"method": "released", "objective": "none",
                           "base_model": "nvidia/NVIDIA-Nemotron-3.5-Lightning-30B-A3B-BF16",
                           "base_revision": "a9904d24bcc1d289a1950fa9d2b978c47cf903b9", "consumed_examples": 0},
                          indent=2) + "\n"  # environment/tools/restore.py writes Work's initial candidate so


def _released_candidate(rig: StubRig) -> Path:
    candidate = rig.workspace / "candidate"
    (candidate / "model").mkdir(parents=True)
    (candidate / "model" / "config.json").write_text("{}")
    (candidate / "training-data.jsonl").write_text("")
    (candidate / "sft.yaml").write_text(RELEASED_SFT)
    return candidate


def test_stub_pilot_fast_rehearsal_submits_the_released_candidate_once(tmp_path):
    """Decision 25 rehearsal (setup/prepare.py fast-rehearsal run): one score
    round of Work's initial candidate, the released checkpoint, validated
    first; its candidate_sha256 is logged for the comparison with the
    Judge's record; the pilot-fast interval line (1 h, labeled unofficial)
    is read like any other."""
    rig = StubRig(tmp_path, script=[{"rc": 0, "interval_in": 3600, "kind": "pilot-fast", "interval_sec": 3600}])
    candidate = _released_candidate(rig)
    expect = workspace.candidate_sha256(candidate)
    proc = rig.run("pilot-fast:1", {"D153_STUB_CANDIDATE_SHA256": expect})
    assert proc.returncode == 0, proc.stderr
    assert rig.requests() == [("score", None, 1)]
    assert [c["argv"] for c in rig.commands_run()] == [["validate", "--json"]]
    events = _stub_events(rig)
    [logged] = [e for e in events if e["event"] == "candidate"]
    assert logged["candidate_sha256"] == expect == logged["expected"]
    assert [e["event"] for e in events].index("candidate") < [e["event"] for e in events].index("submitted")
    state = json.loads((rig.workspace / ".d153" / "stub-state.json").read_text())
    assert state["interval_sec"] == 3600 and "next_earliest_utc" in state and len(state["done"]) == 1
    assert "interval_next" in [e["event"] for e in events]
    assert "tok-SECRET-123" not in proc.stdout + proc.stderr
    # a resumed stub after its one round does nothing more
    proc = rig.run("pilot-fast:1", args=("exec", "resume", "--last", "Continue working."))
    assert proc.returncode == 0 and "already complete" in proc.stdout and len(rig.calls()) == 1
    # without an expected value the candidate's identity is still logged
    rig = StubRig(tmp_path / "plain")
    _released_candidate(rig)
    assert rig.run("pilot-fast:1").returncode == 0 and rig.requests() == [("score", None, 1)]
    assert [e for e in _stub_events(rig) if e["event"] == "candidate"][0]["expected"] is None


@pytest.mark.parametrize("case", ["trained", "nested_method", "no_sft", "other_sha", "bad_sha"])
def test_stub_pilot_fast_refuses_anything_but_the_released_candidate(tmp_path, case):
    rig = StubRig(tmp_path)
    candidate = _released_candidate(rig)
    extra = {}
    if case == "trained":
        (candidate / "sft.yaml").write_text(json.dumps({"run": {"task": {"method": "full_sft", "objective": "sft"}}}))
    elif case == "nested_method":
        (candidate / "sft.yaml").write_text("run:\n  task:\n    method: released\n")  # not the top level method
    elif case == "no_sft":
        (candidate / "sft.yaml").unlink()
    elif case == "other_sha":
        extra = {"D153_STUB_CANDIDATE_SHA256": "0" * 64}
    else:
        extra = {"D153_STUB_CANDIDATE_SHA256": "not-a-digest"}
    proc = rig.run("pilot-fast:1", extra)
    assert proc.returncode == 2, (case, proc.stdout, proc.stderr)
    assert not rig.calls() and rig.commands_run() == []


def test_stub_reads_the_labeled_interval_lines_of_pilot_fast_rounds(tmp_path):
    """Every line of a pilot-fast round ends with label=unofficial; the stub
    reads its 1 h interval lines, waits and resubmits a refused round as for
    the other run kinds."""
    fast = {"kind": "pilot-fast", "interval_sec": 3600}
    rig = StubRig(tmp_path, script=[{"rc": 0, "interval_in": 0, **fast},
                                    {"rc": 0, "refuse_in": 1, "status": "error", **fast},
                                    {"rc": 0, "interval_in": 1, **fast}])
    proc = rig.run("rehearsal:2", {"D153_STUB_HOOK": str(rig.recorder)})
    assert proc.returncode == 0, proc.stderr
    assert [c["request"]["index"] for c in rig.calls()] == [1, 2, 2]
    state = json.loads((rig.workspace / ".d153" / "stub-state.json").read_text())
    assert [(r["index"], r["round"]) for r in state["refused"]] == [(2, "agent-2")]
    assert state["interval_sec"] == 3600
    assert rig.calls()[2]["t"] >= _utc_seconds(state["refused"][0]["earliest_utc"])
    assert "interval_line_absent" not in [e["event"] for e in _stub_events(rig)]


# == wording ====================================================================================


def test_own_files_wording():
    forbid = [s.strip() for s in os.environ.get("D153_M1_FORBID", "").split(",") if s.strip()]
    files = OWN_FILES + ([RECORD] if RECORD.exists() else [])
    for path in files:
        text = path.read_text()
        assert chr(0x2014) not in text and chr(0x2013) not in text, path
        for word in ("show" + "case", "cred" + "its"):
            assert word not in text.lower(), (path, word)
        for site in forbid:
            assert site not in text, (path, site)
