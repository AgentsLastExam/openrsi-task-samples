"""Tests of the image gate (WP13, ``setup/image_gate/``).

Run from the task root: ``python -m pytest setup/tests/test_image_gate.py``.
Everything below runs offline on loopback: a fake upstream registry with
account token auth and a CDN that serves blobs behind redirects (with range
support), the real ``denylist.json`` plus synthetic benchmark entries whose
content the fake registry holds. Opt in:

* ``D153_IMAGE_GATE_LIVE=1``: an in process gate against the real public
  registries (``D153_IMAGE_GATE_UPSTREAM_CONFIG`` may name a config file
  whose ``[upstream]`` section carries credentials).
* ``D153_IMAGE_GATE_LIVE_FETCH=1``: the deny data rebuilt from the pinned
  registries equals ``denylist.json`` (about 1700 small reads).
* ``D153_IMAGE_GATE_URL=https://<host>[/<path key>]``: a deployed gate.
* ``D153_IMAGE_GATE_E2B=1`` plus ``D153_IMAGE_GATE_URL`` and
  ``RSI_E2B_KEY_FILE``: E2B template builds through the deployed gate.
* The harness compatibility test runs when the vendored RSI-Harness imports
  (its venv) and ``openssl`` is on PATH.
* ``D153_M1_FORBID``: comma separated site strings that must not occur in
  the WP13 files.
"""

from __future__ import annotations

import base64
import contextlib
import copy
import hashlib
import http.client
import json
import os
import re
import shutil
import ssl
import subprocess
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

import pytest

ROOT = Path(__file__).resolve().parents[2]
GATE_DIR = ROOT / "setup" / "image_gate"
HARNESS_SRC = ROOT.parent / "RSI-Harness" / "src"
IMAGES = ROOT / "tests" / "assets" / "images.json"
SPLITS = ROOT / "tests" / "assets" / "splits.json"
MINI = ROOT / "environment" / "swebench" / "images.json"
sys.path.insert(0, str(ROOT / "setup"))

from image_gate import audit as gate_audit  # noqa: E402
from image_gate import denylist as gate_denylist  # noqa: E402
from image_gate.config import ConfigError, GateConfig, load_config, read_secret  # noqa: E402
from image_gate.policy import Denylist, DenylistError, Policy  # noqa: E402
from image_gate.refs import RefError, canonical_repository, normalize_text, parse_reference, split_name  # noqa: E402
from image_gate.server import Gate, make_server  # noqa: E402
from image_gate.upstream import RegistryConfig  # noqa: E402

OCI_INDEX = "application/vnd.oci.image.index.v1+json"
OCI_MANIFEST = "application/vnd.oci.image.manifest.v1+json"
OCI_CONFIG = "application/vnd.oci.image.config.v1+json"
OCI_LAYER = "application/vnd.oci.image.layer.v1.tar+gzip"
DOCKER_MANIFEST = "application/vnd.docker.distribution.manifest.v2+json"
USER, PASSWORD = "robot", "upstream-secret-7f3a"


def sha(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def jbytes(obj: Any) -> bytes:
    return json.dumps(obj, indent=2, sort_keys=True).encode()


IMAGES_DATA = json.loads(IMAGES.read_text())
SPLITS_DATA = json.loads(SPLITS.read_text())
MINI_DATA = json.loads(MINI.read_text())
HELDOUT = sorted(SPLITS_DATA["datasets"]["heldout"]["ids"])
MINI_IDS = sorted(SPLITS_DATA["datasets"]["mini"]["ids"])
TB_IDS = sorted(SPLITS_DATA["datasets"]["tb21"]["ids"])
REAL_DENYLIST = json.loads((GATE_DIR / "denylist.json").read_text())


# -- fake upstream registry ---------------------------------------------------------------


class FakeImage:
    def __init__(self, repo: str, tag: str, layers: list[bytes], config: dict[str, Any],
                 *, index: bool, attestation: bool, manifest_type: str) -> None:
        self.repo = repo
        self.tag = tag
        self.layers = layers
        self.config = jbytes(config)
        self.manifest = jbytes({
            "schemaVersion": 2,
            "mediaType": manifest_type,
            "config": {"mediaType": OCI_CONFIG, "digest": sha(self.config), "size": len(self.config)},
            "layers": [{"mediaType": OCI_LAYER, "digest": sha(b), "size": len(b)} for b in layers],
        })
        self.manifest_type = manifest_type
        self.index: bytes | None = None
        self.children = [sha(self.manifest)]
        if index:
            entries = [{"mediaType": manifest_type, "digest": sha(self.manifest), "size": len(self.manifest),
                        "platform": {"architecture": "amd64", "os": "linux"}}]
            if attestation:
                # Like a BuildKit attestation: specific to its subject image.
                att = jbytes({"schemaVersion": 2, "mediaType": OCI_MANIFEST,
                              "config": {"mediaType": OCI_CONFIG, "digest": sha(b"{}"), "size": 2},
                              "layers": [], "annotations": {"subject": sha(self.manifest)}})
                self.attestation = att
                entries.append({"mediaType": OCI_MANIFEST, "digest": sha(att), "size": len(att),
                                "platform": {"architecture": "unknown", "os": "unknown"},
                                "annotations": {"vnd.docker.reference.type": "attestation-manifest"}})
                self.children.append(sha(att))
            self.index = jbytes({"schemaVersion": 2, "mediaType": OCI_INDEX, "manifests": entries})

    @property
    def top(self) -> bytes:
        return self.index if self.index is not None else self.manifest

    @property
    def top_digest(self) -> str:
        return sha(self.top)

    @property
    def amd64_digest(self) -> str:
        return sha(self.manifest)

    @property
    def config_digest(self) -> str:
        return sha(self.config)

    @property
    def all_digests(self) -> list[str]:
        return sorted({self.top_digest, *self.children})


class _QuietServer(ThreadingHTTPServer):
    def handle_error(self, request: Any, client_address: Any) -> None:
        """Clients that close early (the gate aborting a bad body) are part
        of the tests; no traceback on stderr."""


def _serve(handler: type[BaseHTTPRequestHandler]) -> ThreadingHTTPServer:
    server = _QuietServer(("127.0.0.1", 0), handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    return server


class FakeUpstream:
    """A registry with Docker Hub's shapes: Bearer challenge, token realm that
    needs the account when ``account`` is set, 307 blob redirects to a CDN
    that rejects any Authorization header (as presigned object URLs do)."""

    def __init__(self, *, account: bool = True, cdn_ranges: bool = True, strict_accept: bool = False) -> None:
        self.account = account
        self.cdn_ranges = cdn_ranges
        # Answer 404 for a manifest whose media type the request did not
        # accept (as some registries do for digests).
        self.strict_accept = strict_accept
        self.manifests: dict[tuple[str, str], tuple[bytes, str]] = {}
        self.blobs: dict[str, bytes] = {}
        self.repo_blobs: dict[str, set[str]] = {}
        self.tags: dict[str, list[str]] = {}
        self.corrupt: dict[str, bytes] = {}
        self.events: list[dict[str, Any]] = []
        self.tokens: dict[str, str] = {}
        self.lock = threading.Lock()
        self.cdn = _serve(self._cdn_handler())
        self.registry = _serve(self._registry_handler())

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.registry.server_address[1]}"

    def close(self) -> None:
        for server in (self.registry, self.cdn):
            server.shutdown()
            server.server_close()

    def record(self, **event: Any) -> None:
        with self.lock:
            self.events.append(event)

    def count(self, **match: Any) -> int:
        with self.lock:
            return sum(all(e.get(k) == v for k, v in match.items()) for e in self.events)

    def push(self, repo: str, tag: str, layers: list[bytes], *, env: list[str] | None = None,
             workdir: str = "/work", index: bool = True, attestation: bool = True,
             manifest_type: str = OCI_MANIFEST, config_extra: dict[str, Any] | None = None) -> FakeImage:
        config = {"architecture": "amd64", "os": "linux",
                  "config": {"Env": env or ["PATH=/usr/bin:/bin"], "WorkingDir": workdir},
                  "rootfs": {"type": "layers", "diff_ids": [sha(b) for b in layers]},
                  **(config_extra or {})}
        image = FakeImage(repo, tag, layers, config, index=index, attestation=attestation,
                          manifest_type=manifest_type)
        self.put_image(image)
        return image

    def put_image(self, image: FakeImage, repo: str | None = None, tag: str | None = None) -> None:
        repo = repo or image.repo
        tag = tag or image.tag
        top_type = OCI_INDEX if image.index is not None else image.manifest_type
        self.manifests[(repo, tag)] = (image.top, top_type)
        self.manifests[(repo, image.top_digest)] = (image.top, top_type)
        self.manifests[(repo, image.amd64_digest)] = (image.manifest, image.manifest_type)
        if image.index is not None and len(image.children) > 1:
            self.manifests[(repo, image.children[1])] = (image.attestation, OCI_MANIFEST)
        blobs = self.repo_blobs.setdefault(repo, set())
        for blob in [image.config, *image.layers]:
            self.blobs[sha(blob)] = blob
            blobs.add(sha(blob))
        self.tags.setdefault(repo, [])
        if tag not in self.tags[repo]:
            self.tags[repo].append(tag)

    # -- handlers ------------------------------------------------------------------------

    def _registry_handler(self) -> type[BaseHTTPRequestHandler]:
        up = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a: Any) -> None:
                return

            def _send(self, status: int, body: bytes = b"", headers: dict[str, str] | None = None) -> None:
                self.send_response(status)
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(body)

            def _challenge(self, repo: str) -> None:
                realm = f"{up.url}/token"
                self._send(401, b'{"errors":[{"code":"UNAUTHORIZED"}]}', {
                    "WWW-Authenticate": f'Bearer realm="{realm}",service="fake.registry",'
                                        f'scope="repository:{repo}:pull"'})

            def do_HEAD(self) -> None:
                self.do_GET()

            def do_GET(self) -> None:
                parsed = urllib.parse.urlsplit(self.path)
                auth = self.headers.get("Authorization") or ""
                if parsed.path == "/token":
                    query = dict(urllib.parse.parse_qsl(parsed.query))
                    up.record(server="registry", kind="token", basic=auth.startswith("Basic "),
                              scope=query.get("scope"), service=query.get("service"))
                    if up.account:
                        good = "Basic " + base64.b64encode(f"{USER}:{PASSWORD}".encode()).decode()
                        if auth != good:
                            self._send(401, b'{"details":"incorrect username or password"}')
                            return
                    token = "tok" + hashlib.sha256(os.urandom(8)).hexdigest()[:12]
                    with up.lock:
                        up.tokens[token] = query.get("scope", "")
                    self._send(200, json.dumps({"token": token, "expires_in": 300}).encode(),
                               {"Content-Type": "application/json"})
                    return
                if parsed.path in ("/v2/", "/v2"):
                    self._send(200, b"{}")
                    return
                m = re.match(r"^/v2/(.+)/(manifests|blobs)/([^/]+)$", parsed.path)
                t = re.match(r"^/v2/(.+)/tags/list$", parsed.path)
                repo = (m or t).group(1) if (m or t) else ""
                token = auth[7:] if auth.startswith("Bearer ") else ""
                with up.lock:
                    scope = up.tokens.get(token)
                if scope != f"repository:{repo}:pull":
                    up.record(server="registry", kind="challenge", method=self.command, repo=repo)
                    self._challenge(repo)
                    return
                if t:
                    up.record(server="registry", kind="tags", method=self.command, repo=repo)
                    tags = up.tags.get(repo)
                    if tags is None:
                        self._send(404, b'{"errors":[{"code":"NAME_UNKNOWN"}]}')
                        return
                    query = dict(urllib.parse.parse_qsl(parsed.query))
                    n = int(query.get("n") or 1000)
                    last = query.get("last")
                    ordered = sorted(tags)
                    if last:
                        ordered = [x for x in ordered if x > last]
                    page = ordered[:n]
                    headers = {"Content-Type": "application/json"}
                    if len(ordered) > n:
                        headers["Link"] = f'</v2/{repo}/tags/list?n={n}&last={page[-1]}>; rel="next"'
                    self._send(200, json.dumps({"name": repo, "tags": page}).encode(), headers)
                    return
                assert m is not None
                kind, ref = m.group(2), m.group(3)
                up.record(server="registry", kind=kind[:-1], method=self.command, repo=repo, ref=ref,
                          accept=self.headers.get("Accept"))
                if kind == "manifests":
                    found = up.manifests.get((repo, ref))
                    accept = self.headers.get("Accept") or ""
                    if found is not None and up.strict_accept and found[1] not in accept:
                        found = None
                    if found is None:
                        self._send(404, b'{"errors":[{"code":"MANIFEST_UNKNOWN"}]}')
                        return
                    body, media_type = found
                    self._send(200, body, {"Content-Type": media_type, "Docker-Content-Digest": sha(body),
                                           "RateLimit-Remaining": "77;w=21600"})
                    return
                if ref not in up.repo_blobs.get(repo, set()):
                    self._send(404, b'{"errors":[{"code":"BLOB_UNKNOWN"}]}')
                    return
                port = up.cdn.server_address[1]
                self._send(307, b"", {"Location": f"http://127.0.0.1:{port}/cdn/{ref}?X-Amz-Signature=abc"})

        return H

    def _cdn_handler(self) -> type[BaseHTTPRequestHandler]:
        up = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a: Any) -> None:
                return

            def do_HEAD(self) -> None:
                self.do_GET()

            def do_GET(self) -> None:
                parsed = urllib.parse.urlsplit(self.path)
                digest = parsed.path.rsplit("/", 1)[-1]
                has_auth = "Authorization" in self.headers
                rng = self.headers.get("Range")
                up.record(server="cdn", method=self.command, digest=digest, auth=has_auth, range=rng)
                if has_auth:
                    body = b"<Error>Only one auth mechanism allowed</Error>"
                    self.send_response(400)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    if self.command != "HEAD":
                        self.wfile.write(body)
                    return
                data = up.corrupt.get(digest, up.blobs.get(digest))
                if data is None:
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                match = re.match(r"^bytes=(\d*)-(\d*)$", rng or "")
                if match and up.cdn_ranges and (match.group(1) or match.group(2)):
                    total = len(data)
                    if match.group(1):
                        start = int(match.group(1))
                        end = min(int(match.group(2)), total - 1) if match.group(2) else total - 1
                    else:
                        start, end = max(0, total - int(match.group(2))), total - 1
                    if start >= total:
                        self.send_response(416)
                        self.send_header("Content-Range", f"bytes */{total}")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    part = data[start:end + 1]
                    self.send_response(206)
                    self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
                    self.send_header("Content-Length", str(len(part)))
                    self.end_headers()
                    if self.command != "HEAD":
                        self.wfile.write(part)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Accept-Ranges", "bytes")
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(data)

        return H


# -- the gate under test ----------------------------------------------------------------


class RunningGate:
    # How long records() waits for the pull log to catch up with the answers.
    LOG_WAIT_SEC = 20.0

    def __init__(self, config: GateConfig) -> None:
        self.gate = Gate(config)
        self.server = make_server(self.gate)
        self.port = self.server.server_address[1]
        self.answered = 0  # answers received by request(); each has one pull log line
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05},
                                       daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.gate.log.close()

    def request(self, method: str, path: str, headers: dict[str, str] | None = None
                ) -> tuple[int, dict[str, str], bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        try:
            conn.request(method, path, headers=headers or {})
            resp = conn.getresponse()
            body = resp.read()
            self.answered += 1
            return resp.status, {k.lower(): v for k, v in resp.getheaders()}, body
        finally:
            conn.close()

    def _read_records(self) -> list[dict[str, Any]]:
        return [json.loads(line) for line in self.gate.config.log_path.read_text().splitlines() if line]

    def records(self, until: Callable[[list[dict[str, Any]]], bool] | None = None) -> list[dict[str, Any]]:
        """The pull log. The handler writes a request's line after the last
        byte of its answer (the line carries the duration), so a client can
        hold the whole answer before the line exists. Wait until the log
        has a request line for every answer request() received, and
        ``until`` (for requests sent another way) holds, at most
        LOG_WAIT_SEC; then return what is there and let the test judge."""
        deadline = time.monotonic() + self.LOG_WAIT_SEC
        while True:
            records = self._read_records()
            settled = sum(1 for r in records if "method" in r) >= self.answered
            if (settled and (until is None or until(records))) or time.monotonic() > deadline:
                return records
            time.sleep(0.02)


@pytest.fixture()
def upstream():
    up = FakeUpstream()
    yield up
    up.close()


@pytest.fixture()
def bench(upstream):
    """Synthetic benchmark content held by the fake upstream."""
    held = upstream.push("bench/heldout-alpha", "v1", [b"base-layer-common" * 50, b"heldout testbed tree" * 300])
    tb = upstream.push("bench/tbtask-beta", "v1", [b"base-layer-common" * 50, b"tb task files" * 200],
                       index=False, manifest_type=DOCKER_MANIFEST)
    mini = upstream.push("bench/mini-gamma", "v1", [b"base-layer-common" * 50, b"mini testbed" * 100])
    allowed = upstream.push("library/busybox", "1.36",
                            [os.urandom(3000) + b"busybox-rootfs" * 400, b"busybox config layer" * 10],
                            env=["PATH=/bin", "LANG=C"], workdir="/srv")
    return {"held": held, "tb": tb, "mini": mini, "allowed": allowed}


def synthetic_denylist(bench: dict[str, FakeImage]) -> dict[str, Any]:
    raw = copy.deepcopy(REAL_DENYLIST)
    held, tb, mini = bench["held"], bench["tb"], bench["mini"]
    raw["images"]["zz-synthetic-held"] = {
        "kind": "swe", "split": "heldout", "repositories": ["docker.io/bench/heldout-alpha"],
        "tags": ["docker.io/bench/heldout-alpha:v1"], "digests": held.all_digests,
        "config_digests": [held.config_digest], "content_layers": [sha(held.layers[1])],
        "template": None, "pending": False}
    raw["images"]["zz-synthetic-tb"] = {
        "kind": "tb", "split": "tb21", "repositories": ["docker.io/bench/tbtask-beta"],
        "tags": ["docker.io/bench/tbtask-beta:v1"], "digests": tb.all_digests,
        "config_digests": [tb.config_digest], "content_layers": [sha(tb.layers[1])],
        "template": None, "pending": False}
    raw["images"]["zz-synthetic-mini"] = {
        "kind": "swe", "split": "mini", "repositories": ["docker.io/bench/mini-gamma"],
        "tags": ["docker.io/bench/mini-gamma:v1"], "digests": mini.all_digests,
        "config_digests": [mini.config_digest], "content_layers": [sha(mini.layers[1])],
        "template": None, "pending": False}
    raw["exceptions"]["zz-synthetic-mini"] = {
        "repository": "docker.io/bench/mini-gamma", "digests": mini.all_digests,
        "blobs": sorted({mini.config_digest, *(sha(layer) for layer in mini.layers)})}
    return raw


def make_config(tmp_path: Path, up: FakeUpstream, raw: dict[str, Any], **over: Any) -> GateConfig:
    deny = tmp_path / "denylist.json"
    deny.write_text(json.dumps(raw))
    registries = {
        "docker.io": RegistryConfig(key="docker.io", endpoint=up.url, username=USER, password=PASSWORD,
                                    require_auth=True),
        "mirror.gcr.io": RegistryConfig(key="mirror.gcr.io", endpoint=up.url, username=USER,
                                        password=PASSWORD),
    }
    values: dict[str, Any] = dict(registries=registries, log_path=tmp_path / "pulls.jsonl", listen_port=0,
                                  denylist=deny, skip_pin_check=True,
                                  manifest_cache_dir=tmp_path / "manifests")
    values.update(over)
    return GateConfig(**values)


@pytest.fixture()
def gate(tmp_path, upstream, bench):
    running = RunningGate(make_config(tmp_path, upstream, synthetic_denylist(bench)))
    yield running
    running.close()


ACCEPT_ALL = ("application/vnd.oci.image.index.v1+json, application/vnd.docker.distribution.manifest.list.v2+json, "
              "application/vnd.oci.image.manifest.v1+json, application/vnd.docker.distribution.manifest.v2+json")


# -- references and names ------------------------------------------------------------------


def test_split_name_defaults_and_aliases():
    assert split_name("ubuntu").canonical == "docker.io/library/ubuntu"
    assert split_name("docker.io/ubuntu").canonical == "docker.io/library/ubuntu"
    assert split_name("index.docker.io/foo/bar").canonical == "docker.io/foo/bar"
    assert split_name("registry-1.docker.io/foo/bar").registry == "docker.io"
    mirror = split_name("mirror.gcr.io/alexgshaw/regex-log")
    assert (mirror.registry, mirror.canonical) == ("mirror.gcr.io", "docker.io/alexgshaw/regex-log")
    assert split_name("mirror.gcr.io/ubuntu").canonical == "docker.io/library/ubuntu"
    ghcr = split_name("ghcr.io/org/tool")
    assert (ghcr.registry, ghcr.remote, ghcr.canonical) == ("ghcr.io", "org/tool", "ghcr.io/org/tool")
    for bad in ("", "UPPER/case", "a//b", "foo/../bar", "x" * 300):
        with pytest.raises(RefError):
            split_name(bad)


def test_parse_reference_matches_harness_grammar():
    ref = parse_reference("gate.example.test/docker.io/library/ubuntu@sha256:" + "a" * 64)
    assert (ref.domain, ref.remote, ref.reference) == ("gate.example.test", "docker.io/library/ubuntu",
                                                       "sha256:" + "a" * 64)
    assert parse_reference("ubuntu").text == "docker.io/library/ubuntu:latest"
    assert parse_reference("gate.example.test/ubuntu:24.04").remote == "ubuntu"
    with pytest.raises(RefError):
        parse_reference("x@sha512:" + "a" * 128)


def _harness_module(name: str) -> Any:
    """A module of the vendored RSI-Harness, or a skip when its
    dependencies are not installed in this interpreter."""
    import importlib

    sys.path.insert(0, str(HARNESS_SRC))
    try:
        return importlib.import_module(name)
    except Exception as error:  # noqa: BLE001
        pytest.skip(f"the vendored RSI-Harness is not importable here ({type(error).__name__})")
    finally:
        sys.path.remove(str(HARNESS_SRC))


def test_parse_reference_equals_harness_pull_reference():
    pull_reference = _harness_module("rsi_harness.runtime.sandbox_images").pull_reference
    key = "k3y" + "0" * 20
    for value in ("ubuntu", "gate.example.test/ghcr.io/org/tool:1.2", "localhost:5000/a/b@sha256:" + "b" * 64,
                  "index.docker.io/foo/bar", f"gate.example.test/{key}/docker.io/library/python:3.12-slim",
                  "gate.example.test/mirror.gcr.io/swebench/sweb.eval.x86_64.django_1776_django-11790@sha256:"
                  + "c" * 64, "gate.example.test:8443/library/busybox:1.36"):
        repository, tag = pull_reference(value)
        parsed = parse_reference(value)
        assert (f"{parsed.domain}/{parsed.remote}", parsed.reference) == (repository, tag)


def test_normalize_text_spellings():
    for text in ("swebench/sweb.eval.x86_64.django_1776_django-12050", "x/y:django__django-12050",
                 "xingyaoww/sweb.eval.x86_64.django_s_django-12050"):
        assert "django-12050" in normalize_text(text)


# -- the real deny data --------------------------------------------------------------------


def test_real_denylist_consistent_with_pins():
    assert gate_denylist.verify_static(REAL_DENYLIST, IMAGES, SPLITS, MINI) == []
    deny = Denylist.load(GATE_DIR / "denylist.json")
    deny.check_sources({"images_json": IMAGES, "exceptions_json": MINI, "splits_json": SPLITS})
    images = REAL_DENYLIST["images"]
    assert len(images) == 589 == len(IMAGES_DATA)
    assert sum(e["split"] == "heldout" for e in images.values()) == 450
    assert sum(e["split"] == "mini" for e in images.values()) == 50
    assert sum(e["split"] == "tb21" for e in images.values()) == 89
    assert sorted(REAL_DENYLIST["exceptions"]) == MINI_IDS == sorted(MINI_DATA)
    # Decision 8 (2026-10-05): the derived qemu images are pinned; each entry denies the
    # derived image and the upstream image it derives from.
    assert sorted(t for t, e in images.items() if e["pending"]) == []
    for task in ("qemu-alpine-ssh", "qemu-startup"):
        pin, entry = IMAGES_DATA[task], images[task]
        assert entry["kind"] == "derived" and entry["template"] == pin["template"] is not None
        for ref in (pin["ref"], pin["upstream"]["ref"]):
            assert canonical_repository(ref.split("@", 1)[0]) in entry["repositories"]
        assert {pin["index_digest"], pin["upstream"]["index_digest"]} <= set(entry["digests"])
        assert len(entry["config_digests"]) == 2 and entry["content_layers"]
    for task in HELDOUT:
        assert len(images[task]["content_layers"]) == 1, task
        assert len(images[task]["config_digests"]) == 1
        assert len(images[task]["digests"]) >= 2
    for task in MINI_IDS:
        assert len(images[task]["content_layers"]) == 1, task
        blobs = set(REAL_DENYLIST["exceptions"][task]["blobs"])
        assert set(images[task]["content_layers"]) | set(images[task]["config_digests"]) <= blobs
    tb_with_layers = [t for t in TB_IDS if images[t]["content_layers"]]
    assert len(tb_with_layers) >= 80
    # Denied content layers are never a layer of a mini image or an exception digest.
    mini_digests = {d for e in REAL_DENYLIST["exceptions"].values() for d in e["digests"]}
    mini_blobs = {d for e in REAL_DENYLIST["exceptions"].values() for d in e["blobs"]}
    denied = {d for t, e in images.items() if t not in REAL_DENYLIST["exceptions"] for d in e["content_layers"]}
    assert not denied & mini_digests and not denied & mini_blobs
    assert not {d for e in images.values() for d in e["content_layers"]} & set(REAL_DENYLIST["never_deny_blobs"])
    assert REAL_DENYLIST["name_rules"]["benchmark_names"] == list(gate_denylist.BENCHMARK_NAMES)


def test_denylist_drift_refuses(tmp_path):
    deny = Denylist.load(GATE_DIR / "denylist.json")
    changed = tmp_path / "images.json"
    changed.write_text(IMAGES.read_text().replace("d153-", "d153x", 1))
    with pytest.raises(DenylistError, match="changed since"):
        deny.check_sources({"images_json": changed})
    problems = gate_denylist.verify_static(REAL_DENYLIST, changed, SPLITS, MINI)
    assert any("images_json sha256" in p for p in problems)


def test_denylist_rejects_bad_entries():
    raw = copy.deepcopy(REAL_DENYLIST)
    raw["images"]["django__django-15268"]["digests"].append("sha256:nothex")
    with pytest.raises(DenylistError):
        Denylist.from_raw(raw)
    raw = copy.deepcopy(REAL_DENYLIST)
    raw["images"]["django__django-15268"]["content_layers"].append(
        "sha256:4f4fb700ef54461cfa02571ae0db9a0dc1e0cdb5577484a6d75e68dc38e8acc1")
    with pytest.raises(DenylistError, match="never denied"):
        Denylist.from_raw(raw)


@pytest.fixture(scope="module")
def real_policy():
    deny = Denylist.load(GATE_DIR / "denylist.json")
    return Policy(deny, registries=frozenset({"docker.io", "mirror.gcr.io", "ghcr.io", "quay.io"}))


def _decide(policy: Policy, path_name: str, reference: str, kind: str = "manifest"):
    return policy.check_name(split_name(path_name), reference, kind)


def test_policy_refuses_benchmark_names_and_digests(real_policy):
    held = IMAGES_DATA[HELDOUT[0]]
    repo = held["ref"].split("@")[0]
    remote = repo.split("/", 1)[1]
    cases = [
        (repo, "latest", "repository"),
        (f"docker.io/{remote}", "latest", "repository"),
        (remote, held["index_digest"], "repository"),
        ("docker.io/someone/innocent", held["amd64_digest"], "digest"),
        ("ghcr.io/someone/innocent", held["index_digest"], "digest"),
        ("docker.io/alexgshaw/regex-log", "20251031", "repository"),
        ("mirror.gcr.io/alexgshaw/regex-log", "latest", "repository"),
        ("docker.io/someone/innocent", IMAGES_DATA["regex-log"]["amd64_digest"], "digest"),
        ("docker.io/alexgshaw/qemu-startup", "20251031", "repository"),
        ("docker.io/xingyaoww/sweb.eval.x86_64.django_s_django-15268", "latest", "swe-instance"),
        ("ghcr.io/epoch-research/swe-bench.eval.x86_64.django__django-15268", "latest", "swe-instance"),
        ("docker.io/foo/swebench-verified", "django__django-15268", "swe-instance"),
        ("docker.io/foo/bar", "scikit-learn__scikit-learn-10297", "swe-instance"),
        ("ghcr.io/epoch-research/swe-bench.eval.x86_64.django__django-99991", "latest", "swe-eval-copy"),
        ("docker.io/swebench/sweb.eval.x86_64.sympy_1776_sympy-99992", "latest", "swe-eval-copy"),
        ("ghcr.io/someone/terminal-bench", "regex-log", "tb-task"),
        ("docker.io/someone/tbench-regex-log", "latest", "tb-task"),
        ("quay.io/x/t-bench/fix-git", "v2", "tb-task"),
        ("registry.example.test/a/b", "1", "registry"),
    ]
    for path_name, reference, rule in cases:
        decision = _decide(real_policy, path_name, reference)
        assert not decision.allowed and decision.rule == rule, (path_name, reference, decision)


def test_policy_serves_public_images(real_policy):
    for path_name, reference in [
        ("ubuntu", "24.04"),
        ("docker.io/library/python", "3.13-slim-bookworm"),
        ("docker.io/alexgshaw/t-bench-python-3-13", "latest"),
        ("docker.io/xingyaoww/sweb.eval.x86_64.pandas-dev_s_pandas-12345", "latest"),
        ("docker.io/swebench/sweb.env.py.x86_64.88a7f6a4c0d1b3c2", "latest"),
        ("ghcr.io/org/django-app", "4.2"),
        ("quay.io/someone/regex-log", "1"),
    ]:
        decision = _decide(real_policy, path_name, reference)
        assert decision.allowed, (path_name, decision)


def test_policy_mini_exception_by_pinned_digest_only(real_policy):
    task = MINI_IDS[0]
    pin = MINI_DATA[task]
    repo = pin["ref"].split("@")[0]
    for digest in (pin["index_digest"], pin["amd64_digest"]):
        decision = _decide(real_policy, repo, digest)
        assert decision.allowed and decision.exception
        assert _decide(real_policy, "docker.io/" + repo.split("/", 1)[1], digest).allowed
    assert _decide(real_policy, repo, "latest").rule == "repository"
    assert _decide(real_policy, "docker.io/someone/copy", pin["index_digest"]).rule == "digest"
    held_digest = IMAGES_DATA[HELDOUT[0]]["index_digest"]
    assert not _decide(real_policy, repo, held_digest).allowed
    strict = Policy(real_policy.denylist, registries=real_policy.registries, exceptions=False)
    assert _decide(strict, repo, pin["index_digest"]).rule == "repository"
    # Only the blobs of the pinned image are served from the mini repository.
    for blob in REAL_DENYLIST["exceptions"][task]["blobs"]:
        decision = _decide(real_policy, repo, blob, "blob")
        assert decision.allowed and decision.exception, blob
    assert _decide(real_policy, repo, "sha256:" + "c" * 64, "blob").rule == "repository"
    held_layer = REAL_DENYLIST["images"][HELDOUT[0]]["content_layers"][0]
    assert _decide(real_policy, repo, held_layer, "blob").rule == "layer"
    # The mini testbed layer is servable under any name while exceptions are
    # on and refused everywhere with exceptions off (all 500 refused).
    mini_layer = REAL_DENYLIST["images"][task]["content_layers"][0]
    assert _decide(real_policy, "ubuntu", mini_layer, "blob").allowed
    assert _decide(strict, "ubuntu", mini_layer, "blob").rule == "layer"
    assert _decide(strict, repo, mini_layer, "blob").rule == "layer"
    mini_config = REAL_DENYLIST["images"][task]["config_digests"][0]
    assert _decide(strict, "ubuntu", mini_config, "blob").rule == "config"


def test_policy_blob_rules(real_policy):
    entry = REAL_DENYLIST["images"][HELDOUT[3]]
    assert _decide(real_policy, "docker.io/someone/innocent", entry["content_layers"][0], "blob").rule == "layer"
    assert _decide(real_policy, "docker.io/someone/innocent", entry["config_digests"][0], "blob").rule == "config"
    tb_layer = REAL_DENYLIST["images"]["break-filter-js-from-html"]["content_layers"][0]
    assert _decide(real_policy, "ubuntu", tb_layer, "blob").rule == "layer"
    assert _decide(real_policy, "docker.io/alexgshaw/regex-log", "sha256:" + "d" * 64, "blob").rule == "repository"
    empty = "sha256:4f4fb700ef54461cfa02571ae0db9a0dc1e0cdb5577484a6d75e68dc38e8acc1"
    assert _decide(real_policy, "ubuntu", empty, "blob").allowed
    # A benchmark manifest asked for on the blobs endpoint.
    assert _decide(real_policy, "ubuntu", entry["digests"][0], "blob").rule == "digest"
    mini = MINI_DATA[MINI_IDS[2]]
    mini_repo = mini["ref"].split("@")[0]
    assert _decide(real_policy, mini_repo, mini["index_digest"], "blob").rule == "digest"
    assert _decide(real_policy, "ubuntu", mini["index_digest"], "blob").rule == "digest"


def test_policy_allowlist_and_operator_globs(real_policy):
    allow = Policy(real_policy.denylist, registries=real_policy.registries, mode="allowlist",
                   allow=("docker.io/library/*",))
    assert _decide(allow, "ubuntu", "24.04").allowed
    assert _decide(allow, "ghcr.io/org/tool", "1").rule == "allowlist"
    pin = MINI_DATA[MINI_IDS[1]]
    assert _decide(allow, pin["ref"].split("@")[0], pin["index_digest"]).allowed
    with pytest.raises(ValueError):
        Policy(real_policy.denylist, registries=real_policy.registries, mode="allowlist")
    strict = Policy(real_policy.denylist, registries=real_policy.registries, extra_deny_globs=("*/sweb.eval.*",))
    assert _decide(strict, "docker.io/xingyaoww/sweb.eval.x86_64.pandas-dev_s_pandas-12345", "x").rule == "operator-glob"


def test_check_manifest_content_rules(real_policy):
    name = split_name("docker.io/someone/innocent")
    entry = REAL_DENYLIST["images"][HELDOUT[5]]
    index = jbytes({"schemaVersion": 2, "mediaType": OCI_INDEX, "manifests": [
        {"mediaType": OCI_MANIFEST, "digest": entry["digests"][0], "size": 1,
         "platform": {"architecture": "amd64", "os": "linux"}}]})
    assert real_policy.check_manifest(name, sha(index), index, False).rule == "child-digest"
    copy_by_config = jbytes({"schemaVersion": 2, "mediaType": DOCKER_MANIFEST,
                             "config": {"digest": entry["config_digests"][0], "size": 1}, "layers": []})
    assert real_policy.check_manifest(name, sha(copy_by_config), copy_by_config, False).rule == "config"
    derived = jbytes({"schemaVersion": 2, "mediaType": OCI_MANIFEST, "config": {"digest": sha(b"c"), "size": 1},
                      "layers": [{"digest": sha(b"base"), "size": 4},
                                 {"digest": entry["content_layers"][0], "size": 9}]})
    assert real_policy.check_manifest(name, sha(derived), derived, False).rule == "layer"
    schema1 = jbytes({"schemaVersion": 1, "fsLayers": [{"blobSum": entry["content_layers"][0]}]})
    assert real_policy.check_manifest(name, sha(schema1), schema1, False).rule == "layer"
    assert real_policy.check_manifest(name, sha(b"nope"), b"nope", False).rule == "manifest-invalid"
    fine = jbytes({"schemaVersion": 2, "config": {"digest": sha(b"c")}, "layers": [{"digest": sha(b"l")}]})
    assert real_policy.check_manifest(name, sha(fine), fine, False).allowed


# -- the gate over HTTP --------------------------------------------------------------------


def test_ping_and_health(gate):
    status, headers, body = gate.request("GET", "/v2/")
    assert status == 200 and body == b"{}"
    assert headers["docker-distribution-api-version"] == "registry/2.0"
    status, _, body = gate.request("GET", "/_gate/health")
    assert status == 200 and json.loads(body)["mode"] == "denylist"


def test_pull_allowed_image_digest_preserving(gate, upstream, bench):
    image = bench["allowed"]
    status, headers, body = gate.request("GET", "/v2/library/busybox/manifests/1.36", {"Accept": ACCEPT_ALL})
    assert status == 200
    assert body == image.index and headers["docker-content-digest"] == image.top_digest == sha(body)
    assert headers["content-type"] == OCI_INDEX
    child = json.loads(body)["manifests"][0]["digest"]
    status, headers, body = gate.request("GET", f"/v2/docker.io/library/busybox/manifests/{child}",
                                         {"Accept": ACCEPT_ALL})
    assert status == 200 and body == image.manifest and headers["docker-content-digest"] == child
    manifest = json.loads(body)
    for blob in [manifest["config"], *manifest["layers"]]:
        status, headers, data = gate.request("GET", f"/v2/busybox/blobs/{blob['digest']}")
        assert status == 200 and sha(data) == blob["digest"] and len(data) == blob["size"]
        assert headers["docker-content-digest"] == blob["digest"]
    config = json.loads(gate.request("GET", f"/v2/busybox/blobs/{image.config_digest}")[2])
    assert config["config"]["WorkingDir"] == "/srv"
    # The CDN never saw the upstream credentials or token.
    assert upstream.count(server="cdn") > 0 and upstream.count(server="cdn", auth=True) == 0
    # Upstream tokens were requested with the account (no anonymous token).
    assert upstream.count(kind="token") > 0 and upstream.count(kind="token", basic=False) == 0
    assert upstream.count(kind="token", scope="repository:library/busybox:pull") > 0


def test_head_manifest_and_blob(gate, bench):
    image = bench["allowed"]
    status, headers, body = gate.request("HEAD", "/v2/library/busybox/manifests/1.36", {"Accept": ACCEPT_ALL})
    assert status == 200 and body == b""
    assert headers["docker-content-digest"] == image.top_digest
    assert int(headers["content-length"]) == len(image.index)
    layer = image.layers[0]
    status, headers, body = gate.request("HEAD", f"/v2/library/busybox/blobs/{sha(layer)}")
    assert status == 200 and body == b"" and int(headers["content-length"]) == len(layer)
    assert headers["docker-content-digest"] == sha(layer) and headers["accept-ranges"] == "bytes"
    status, _, _ = gate.request("HEAD", "/v2/library/busybox/manifests/nope")
    assert status == 404


def test_manifest_cache_and_head_resolution(gate, upstream, bench):
    path = "/v2/library/busybox/manifests/1.36"
    gate.request("GET", path, {"Accept": ACCEPT_ALL})
    gets = upstream.count(kind="manifest", method="GET", repo="library/busybox")
    for _ in range(3):
        assert gate.request("GET", path, {"Accept": ACCEPT_ALL})[0] == 200
    assert upstream.count(kind="manifest", method="GET", repo="library/busybox") == gets
    assert upstream.count(kind="manifest", method="HEAD", repo="library/busybox") >= 4
    hits = [r for r in gate.records() if r.get("kind") == "manifest" and r.get("cache") == "hit"]
    assert len(hits) >= 3
    by_digest = f"/v2/library/busybox/manifests/{bench['allowed'].top_digest}"
    before = upstream.count(server="registry")
    assert gate.request("GET", by_digest)[0] == 200
    assert upstream.count(server="registry") == before


def test_range_requests(gate, upstream, bench):
    layer = bench["allowed"].layers[0]
    path = f"/v2/library/busybox/blobs/{sha(layer)}"
    status, headers, body = gate.request("GET", path, {"Range": "bytes=5-20"})
    assert status == 206 and body == layer[5:21]
    assert headers["content-range"] == f"bytes 5-20/{len(layer)}"
    status, headers, body = gate.request("GET", path, {"Range": "bytes=100-"})
    assert status == 206 and body == layer[100:]
    status, headers, body = gate.request("GET", path, {"Range": "bytes=-7"})
    assert status == 206 and body == layer[-7:]
    status, headers, _ = gate.request("GET", path, {"Range": f"bytes={len(layer) + 10}-"})
    assert status == 416 and headers["content-range"] == f"bytes */{len(layer)}"
    # A multi range request is answered with the full verified body.
    status, _, body = gate.request("GET", path, {"Range": "bytes=0-1,5-6"})
    assert status == 200 and body == layer
    assert upstream.count(server="cdn", range="bytes=5-20") == 1


def test_range_when_upstream_ignores_it(tmp_path, bench):
    up = FakeUpstream(cdn_ranges=False)
    try:
        image = up.push("library/alpine", "3", [os.urandom(5000)])
        running = RunningGate(make_config(tmp_path, up, synthetic_denylist(bench)))
        try:
            layer = image.layers[0]
            status, headers, body = running.request("GET", f"/v2/alpine/blobs/{sha(layer)}",
                                                    {"Range": "bytes=1000-1999"})
            assert status == 206 and body == layer[1000:2000]
            assert headers["content-range"] == f"bytes 1000-1999/{len(layer)}"
            status, _, body = running.request("GET", f"/v2/alpine/blobs/{sha(layer)}", {"Range": "bytes=-10"})
            assert status == 206 and body == layer[-10:]
        finally:
            running.close()
    finally:
        up.close()


def test_refusal_by_tag_never_contacts_upstream(gate, upstream):
    held = IMAGES_DATA[HELDOUT[7]]
    remote = held["ref"].split("@")[0].split("/", 1)[1]
    before = len(upstream.events)
    for path in (f"/v2/{remote}/manifests/latest",
                 f"/v2/mirror.gcr.io/{remote}/manifests/latest",
                 f"/v2/docker.io/{remote}/manifests/{held['index_digest']}",
                 "/v2/alexgshaw/regex-log/manifests/20251031",
                 "/v2/xingyaoww/sweb.eval.x86_64.django_s_django-15268/manifests/latest",
                 f"/v2/someone/innocent/manifests/{held['amd64_digest']}",
                 f"/v2/{remote}/blobs/{REAL_DENYLIST['images'][HELDOUT[7]]['content_layers'][0]}",
                 f"/v2/{remote}/tags/list"):
        for method in ("GET", "HEAD"):
            status, headers, body = gate.request(method, path, {"Accept": ACCEPT_ALL})
            assert status == 403, (method, path)
            if method == "GET":
                assert json.loads(body)["errors"][0]["code"] == "DENIED"
    assert len(upstream.events) == before


def test_refusal_by_digest_after_resolution(gate, upstream, bench):
    held = bench["held"]
    # Byte identical copy under an innocent name, pulled by tag: refused on the
    # resolved digest.
    upstream.put_image(held, repo="someone/copy", tag="v9")
    status, _, body = gate.request("GET", "/v2/someone/copy/manifests/v9", {"Accept": ACCEPT_ALL})
    assert status == 403 and json.loads(body)["errors"][0]["detail"]["rule"] == "digest"
    status, _, _ = gate.request("HEAD", "/v2/someone/copy/manifests/v9", {"Accept": ACCEPT_ALL})
    assert status == 403
    # By digest reference: refused before any upstream request.
    before = upstream.count(server="registry")
    for digest in held.all_digests:
        assert gate.request("GET", f"/v2/someone/copy/manifests/{digest}")[0] == 403
    assert upstream.count(server="registry") == before
    # An index that lists the benchmark manifest under a new index digest.
    index = jbytes({"schemaVersion": 2, "mediaType": OCI_INDEX, "manifests": [
        {"mediaType": OCI_MANIFEST, "digest": held.amd64_digest, "size": len(held.manifest),
         "platform": {"architecture": "amd64", "os": "linux"}}]})
    upstream.manifests[("someone/reindexed", "v1")] = (index, OCI_INDEX)
    status, _, body = gate.request("GET", "/v2/someone/reindexed/manifests/v1", {"Accept": ACCEPT_ALL})
    assert status == 403 and json.loads(body)["errors"][0]["detail"]["rule"] == "child-digest"
    # A re-pushed copy with other manifest bytes but the same config.
    repushed = jbytes({"schemaVersion": 2, "mediaType": DOCKER_MANIFEST,
                       "config": {"mediaType": "application/vnd.docker.container.image.v1+json",
                                  "digest": held.config_digest, "size": len(held.config)},
                       "layers": [{"mediaType": "application/vnd.docker.image.rootfs.diff.tar.gzip",
                                   "digest": sha(held.layers[0] + b"x"), "size": 1}]})
    upstream.manifests[("someone/repushed", "v1")] = (repushed, DOCKER_MANIFEST)
    status, _, body = gate.request("GET", "/v2/someone/repushed/manifests/v1", {"Accept": ACCEPT_ALL})
    assert status == 403 and json.loads(body)["errors"][0]["detail"]["rule"] == "config"
    # An image built on the benchmark image (its content layer plus one more).
    derived = upstream.push("someone/derived", "v1", [held.layers[0], held.layers[1], b"extra tooling" * 20])
    status, _, body = gate.request("GET", "/v2/someone/derived/manifests/v1", {"Accept": ACCEPT_ALL})
    assert status == 403
    status, _, body = gate.request("GET", f"/v2/someone/derived/manifests/{derived.amd64_digest}")
    assert status == 403 and json.loads(body)["errors"][0]["detail"]["rule"] == "layer"
    # Its denied layer is refused as a blob under any name; its other layers are not.
    assert gate.request("GET", f"/v2/someone/derived/blobs/{sha(held.layers[1])}")[0] == 403
    assert gate.request("GET", f"/v2/someone/derived/blobs/{sha(held.layers[0])}")[0] == 200
    assert gate.request("GET", f"/v2/someone/derived/blobs/{held.config_digest}")[0] == 403
    # The benchmark repository itself, by tag, never reaches the upstream.
    before = upstream.count(server="registry")
    assert gate.request("GET", "/v2/bench/heldout-alpha/manifests/v1")[0] == 403
    assert gate.request("GET", "/v2/bench/tbtask-beta/manifests/v1")[0] == 403
    assert upstream.count(server="registry") == before


def test_single_manifest_tb_style_refused_by_digest(gate, upstream, bench):
    tb = bench["tb"]
    upstream.put_image(tb, repo="mirror/tb-copy", tag="latest")
    status, _, body = gate.request("GET", "/v2/mirror/tb-copy/manifests/latest", {"Accept": ACCEPT_ALL})
    assert status == 403 and json.loads(body)["errors"][0]["detail"]["rule"] == "digest"


def test_exception_served_only_by_pinned_digest(gate, upstream, bench):
    mini = bench["mini"]
    status, headers, body = gate.request("GET", f"/v2/bench/mini-gamma/manifests/{mini.top_digest}",
                                         {"Accept": ACCEPT_ALL})
    assert status == 200 and body == mini.index
    status, _, body = gate.request("GET", f"/v2/bench/mini-gamma/manifests/{mini.amd64_digest}")
    assert status == 200 and body == mini.manifest
    for blob in (mini.config, *mini.layers):
        status, _, data = gate.request("GET", f"/v2/bench/mini-gamma/blobs/{sha(blob)}")
        assert status == 200 and data == blob
    assert gate.request("GET", "/v2/bench/mini-gamma/manifests/v1")[0] == 403
    upstream.put_image(mini, repo="someone/mini-copy", tag="v1")
    assert gate.request("GET", f"/v2/someone/mini-copy/manifests/{mini.top_digest}")[0] == 403
    rec = [r for r in gate.records() if r.get("exception")]
    assert rec and all(r["repository"] == "docker.io/bench/mini-gamma" for r in rec)


def test_upstream_auth_required(tmp_path, upstream, bench):
    """The fake upstream refuses anonymous tokens; without the account the
    gate cannot pull, with it the gate can (no anonymous fallback)."""
    registries = {"docker.io": RegistryConfig(key="docker.io", endpoint=upstream.url)}
    running = RunningGate(make_config(tmp_path, upstream, synthetic_denylist(bench), registries=registries))
    try:
        status, _, body = running.request("GET", "/v2/library/busybox/manifests/1.36")
        assert status == 403 and "upstream" in json.loads(body)["errors"][0]["message"]
    finally:
        running.close()
    with pytest.raises(ValueError, match="require_auth"):
        RegistryConfig(key="docker.io", endpoint=upstream.url, require_auth=True)


def test_credentials_only_to_trusted_token_hosts(tmp_path, upstream, bench):
    """A realm on another host gets the account only when listed in token_hosts."""
    from image_gate.upstream import UpstreamClient, UpstreamError

    other = urllib.parse.urlsplit(upstream.url)
    registry = RegistryConfig(key="docker.io", endpoint=f"http://localhost:{other.port}", username=USER,
                              password=PASSWORD, require_auth=True)
    client = UpstreamClient({"docker.io": registry})
    with pytest.raises(UpstreamError, match="not trusted"):
        client.open("docker.io", "GET", "/v2/library/busybox/manifests/1.36", repository="library/busybox")
    registry.token_hosts = ("127.0.0.1",)
    with client.open("docker.io", "GET", "/v2/library/busybox/manifests/1.36",
                     {"Accept": ACCEPT_ALL}, repository="library/busybox") as resp:
        assert resp.status == 200 and resp.read() == bench["allowed"].index
    assert client.stats["authenticated_tokens"] >= 1


def test_credentials_never_over_plain_http_realm(monkeypatch):
    """With an HTTPS registry the account never goes to a plain HTTP token
    realm, even on a trusted host (offline: the transport is replaced)."""
    from image_gate.upstream import UpstreamClient, UpstreamError

    sent: list[tuple[str, dict[str, str]]] = []

    class TokenResponse:
        status = 200

        def read_all(self, limit: int) -> bytes:
            return b'{"token": "t0k", "expires_in": 300}'

        def close(self) -> None:
            return None

    def fake_send(registry: Any, method: str, url: str, headers: dict[str, str]) -> TokenResponse:
        sent.append((url, dict(headers)))
        return TokenResponse()

    scope = "repository:library/busybox:pull"
    secure = RegistryConfig(key="docker.io", endpoint="https://registry.example.test", username=USER,
                            password=PASSWORD, require_auth=True, token_hosts=("auth.example.test",))
    client = UpstreamClient({"docker.io": secure})
    monkeypatch.setattr(client, "_send", fake_send)
    for realm in ("http://registry.example.test/token", "http://auth.example.test/token",
                  "https://elsewhere.example.test/token"):
        with pytest.raises(UpstreamError, match="not trusted"):
            client._fetch_token(secure, {"realm": realm}, scope)
    assert sent == []
    token, account = client._fetch_token(secure, {"realm": "https://auth.example.test/token"}, scope)
    assert (token, account) == ("t0k", True) and sent[-1][1]["Authorization"].startswith("Basic ")
    optional = RegistryConfig(key="ghcr.io", endpoint="https://ghcr.example.test", username=USER,
                              password=PASSWORD)
    other = UpstreamClient({"ghcr.io": optional})
    monkeypatch.setattr(other, "_send", fake_send)
    token, account = other._fetch_token(optional, {"realm": "http://ghcr.example.test/token"}, scope)
    assert not account and "Authorization" not in sent[-1][1]


def test_blob_digest_mismatch_never_completes(gate, upstream, bench):
    layer = bench["allowed"].layers[1]
    upstream.corrupt[sha(layer)] = layer[:-1] + bytes([layer[-1] ^ 1])
    conn = http.client.HTTPConnection("127.0.0.1", gate.port, timeout=30)
    try:
        conn.request("GET", f"/v2/library/busybox/blobs/{sha(layer)}")
        resp = conn.getresponse()
        assert resp.status == 200 and int(resp.getheader("content-length")) == len(layer)
        with pytest.raises(http.client.IncompleteRead):
            resp.read()
    finally:
        conn.close()

    def mine(records):
        return [r for r in records if r.get("reference") == sha(layer) and r.get("method") == "GET"]

    record = mine(gate.records(until=mine))[-1]
    assert record["verified"] is False and record["digest_mismatch"] is True
    assert record["bytes"] < len(layer)


def test_upstream_errors_mapped(gate, upstream):
    status, _, body = gate.request("GET", "/v2/library/nothere/manifests/1")
    assert status == 404 and json.loads(body)["errors"][0]["code"] == "MANIFEST_UNKNOWN"
    status, _, body = gate.request("GET", f"/v2/library/busybox/blobs/sha256:{'e' * 64}")
    assert status == 404 and json.loads(body)["errors"][0]["code"] == "BLOB_UNKNOWN"
    status, _, body = gate.request("GET", f"/v2/library/busybox/manifests/sha256:{'0' * 64}")
    assert status == 404


def test_name_and_method_errors(gate, upstream):
    before = len(upstream.events)
    assert gate.request("GET", "/v2/UPPER/case/manifests/1")[0] == 400
    assert gate.request("GET", "/v2/library/busybox/manifests/bad%20tag")[0] in (400, 404)
    assert gate.request("GET", "/v2/library/busybox/blobs/notadigest")[0] == 400
    assert gate.request("GET", "/v2/quay.io/org/tool/manifests/1")[0] == 403
    for method in ("PUT", "POST", "PATCH", "DELETE"):
        assert gate.request(method, "/v2/library/busybox/manifests/1.36")[0] == 405
    assert gate.request("POST", "/v2/library/busybox/blobs/uploads/")[0] == 405
    assert gate.request("GET", "/v2/_catalog")[0] == 404
    assert gate.request("GET", "/")[0] == 404
    assert len(upstream.events) == before


def test_tags_list_and_link_rewrite(gate, upstream, bench):
    for tag in ("1.35", "1.34", "1.33"):
        upstream.put_image(bench["allowed"], tag=tag)
    status, headers, body = gate.request("GET", "/v2/library/busybox/tags/list?n=2")
    assert status == 200 and json.loads(body)["tags"] == ["1.33", "1.34"]
    assert headers["link"].startswith("</v2/library/busybox/tags/list?n=2&last=1.34>")
    assert gate.request("GET", "/v2/bench/heldout-alpha/tags/list")[0] == 403


def test_pull_log_records_every_request(gate, upstream, bench):
    gate.request("GET", "/v2/")
    gate.request("GET", "/v2/library/busybox/manifests/1.36", {"Accept": ACCEPT_ALL, "User-Agent": "e2b-builder/1"})
    gate.request("GET", "/v2/bench/heldout-alpha/manifests/v1")
    gate.request("PUT", "/v2/library/busybox/manifests/x")
    records = gate.records()
    assert len(records) == 4
    pull = records[1]
    assert pull["kind"] == "manifest" and pull["decision"] == "allowed" and pull["status"] == 200
    assert pull["digest"] == bench["allowed"].top_digest and pull["ua"] == "e2b-builder/1"
    assert pull["repository"] == "docker.io/library/busybox" and pull["registry"] == "docker.io"
    assert pull["upstream_ratelimit_remaining"] == "77;w=21600"
    refused = records[2]
    assert refused["decision"] == "refused" and refused["rule"] == "repository"
    assert refused["task"] == "zz-synthetic-held"
    text = gate.gate.config.log_path.read_text()
    assert PASSWORD not in text and "Bearer" not in text and "Basic" not in text


def test_path_key(tmp_path, upstream, bench):
    key = "k3y" + "0" * 20
    running = RunningGate(make_config(tmp_path, upstream, synthetic_denylist(bench), path_key=key))
    try:
        assert running.request("GET", "/v2/library/busybox/manifests/1.36")[0] == 404
        assert running.request("GET", "/v2/wrongkey0000000000000/library/busybox/manifests/1.36")[0] == 404
        status, _, body = running.request("GET", f"/v2/{key}/library/busybox/manifests/1.36",
                                          {"Accept": ACCEPT_ALL})
        assert status == 200 and body == bench["allowed"].index
        assert running.request("GET", f"/v2/{key}/bench/heldout-alpha/manifests/v1")[0] == 403
        running.records()  # until the pull log has a line for every answer
        text = running.gate.config.log_path.read_text()
        assert key not in text and "/v2/<key>/library/busybox" in text
    finally:
        running.close()
    with pytest.raises(ConfigError):
        make_config(tmp_path, upstream, synthetic_denylist(bench), path_key="Short")


def test_enforce_host_and_forwarded_client(tmp_path, upstream, bench):
    running = RunningGate(make_config(tmp_path, upstream, synthetic_denylist(bench),
                                      public_host="gate.example.test", enforce_host=True,
                                      trust_forwarded=True))
    try:
        assert running.request("GET", "/v2/library/busybox/manifests/1.36")[0] == 404
        status, _, _ = running.request("GET", "/v2/library/busybox/manifests/1.36",
                                       {"Host": "gate.example.test", "X-Forwarded-For": "203.0.113.9, 10.0.0.1",
                                        "Accept": ACCEPT_ALL})
        assert status == 200
        assert running.records()[-1]["client"] == "203.0.113.9"
    finally:
        running.close()


def test_mirror_alias_upstream(gate, upstream, bench):
    status, _, body = gate.request("GET", "/v2/mirror.gcr.io/library/busybox/manifests/1.36", {"Accept": ACCEPT_ALL})
    assert status == 200 and body == bench["allowed"].index
    record = gate.records()[-1]
    assert record["registry"] == "mirror.gcr.io" and record["repository"] == "docker.io/library/busybox"


def test_concurrent_pulls(gate, bench):
    image = bench["allowed"]
    results: list[bool] = []

    def pull() -> None:
        status, _, data = gate.request("GET", f"/v2/library/busybox/blobs/{sha(image.layers[0])}")
        results.append(status == 200 and data == image.layers[0])

    threads = [threading.Thread(target=pull) for _ in range(12)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert results == [True] * 12


def test_cache_answers_only_for_repositories_that_hold_the_digest(gate, upstream, bench):
    """A cached manifest is served under another repository only after the
    upstream confirms that repository holds it (a HEAD, no GET)."""
    image = bench["allowed"]
    assert gate.request("GET", f"/v2/library/busybox/manifests/{image.top_digest}", {"Accept": ACCEPT_ALL})[0] == 200
    status, _, body = gate.request("GET", f"/v2/someone/empty/manifests/{image.top_digest}", {"Accept": ACCEPT_ALL})
    assert status == 404 and json.loads(body)["errors"][0]["code"] == "MANIFEST_UNKNOWN"
    upstream.put_image(image, repo="someone/mirror", tag="1.36")
    gets = upstream.count(kind="manifest", method="GET", repo="someone/mirror")
    for _ in range(2):
        status, headers, body = gate.request("GET", f"/v2/someone/mirror/manifests/{image.top_digest}",
                                             {"Accept": ACCEPT_ALL})
        assert status == 200 and body == image.index and headers["docker-content-digest"] == image.top_digest
    assert upstream.count(kind="manifest", method="GET", repo="someone/mirror") == gets
    # One HEAD per digest and repository: the index and its linux/amd64 child.
    heads = [e["ref"] for e in upstream.events
             if e.get("kind") == "manifest" and e.get("method") == "HEAD" and e.get("repo") == "someone/mirror"]
    assert sorted(heads) == sorted([image.top_digest, image.amd64_digest])


def test_digest_reference_accepts_every_manifest_type(tmp_path, bench):
    """A digest names fixed bytes: the gate asks upstream with every manifest
    type even when the client listed fewer (a strict registry answers 404
    otherwise); a tag keeps the client's own Accept."""
    up = FakeUpstream(strict_accept=True)
    try:
        image = up.push("library/alpine", "3", [os.urandom(4000)])
        running = RunningGate(make_config(tmp_path, up, synthetic_denylist(bench)))
        try:
            narrow = {"Accept": OCI_MANIFEST}
            status, headers, body = running.request("GET", f"/v2/alpine/manifests/{image.top_digest}", narrow)
            assert status == 200 and body == image.index
            accepts = [e["accept"] for e in up.events if e.get("kind") == "manifest" and e.get("method") == "GET"]
            assert accepts and all(OCI_INDEX in a for a in accepts)
            status, _, body = running.request("GET", "/v2/alpine/manifests/3", narrow)
            assert status == 404
            tag_heads = [e["accept"] for e in up.events if e.get("kind") == "manifest" and e.get("ref") == "3"]
            assert tag_heads and all(a == OCI_MANIFEST for a in tag_heads)
        finally:
            running.close()
    finally:
        up.close()


def test_manifest_on_blobs_endpoint_refused(gate, upstream, bench):
    held = bench["held"]
    before = upstream.count(server="registry")
    for digest in held.all_digests:
        assert gate.request("GET", f"/v2/library/busybox/blobs/{digest}")[0] == 403
    assert upstream.count(server="registry") == before
    mini = bench["mini"]
    assert gate.request("GET", f"/v2/library/busybox/blobs/{mini.top_digest}")[0] == 403


def test_exception_repository_serves_only_pinned_blobs(gate, upstream, bench):
    mini = bench["mini"]
    stray = b"an older build of the mini repository" * 40
    upstream.blobs[sha(stray)] = stray
    upstream.repo_blobs["bench/mini-gamma"].add(sha(stray))
    before = upstream.count(server="registry")
    status, _, body = gate.request("GET", f"/v2/bench/mini-gamma/blobs/{sha(stray)}")
    assert status == 403 and json.loads(body)["errors"][0]["detail"]["rule"] == "repository"
    assert gate.request("HEAD", f"/v2/bench/mini-gamma/blobs/{sha(stray)}")[0] == 403
    assert upstream.count(server="registry") == before
    assert gate.request("GET", f"/v2/bench/mini-gamma/blobs/{mini.config_digest}")[0] == 200


def test_strict_mode_refuses_all_benchmark_images(tmp_path, upstream, bench):
    """exceptions = false: the mini images and images built on them are
    refused like the held out ones."""
    mini = bench["mini"]
    derived = upstream.push("someone/on-mini", "v1", [*mini.layers, b"more tools" * 30])
    running = RunningGate(make_config(tmp_path, upstream, synthetic_denylist(bench), exceptions=False))
    try:
        status, _, body = running.request("GET", f"/v2/bench/mini-gamma/manifests/{mini.top_digest}")
        assert status == 403 and json.loads(body)["errors"][0]["detail"]["rule"] == "repository"
        status, _, body = running.request("GET", "/v2/someone/on-mini/manifests/v1", {"Accept": ACCEPT_ALL})
        assert status == 403 and json.loads(body)["errors"][0]["detail"]["rule"] == "layer"
        assert running.request("GET", f"/v2/someone/on-mini/blobs/{sha(mini.layers[1])}")[0] == 403
        assert running.request("GET", f"/v2/someone/on-mini/blobs/{sha(mini.layers[0])}")[0] == 200
    finally:
        running.close()
    # With exceptions on (the default) the same derived image and the mini
    # testbed layer under its name are served; the mini manifest digests stay
    # refused under any name but the mini repository.
    default_dir = tmp_path / "exceptions-on"
    default_dir.mkdir()
    running = RunningGate(make_config(default_dir, upstream, synthetic_denylist(bench)))
    try:
        status, _, body = running.request("GET", "/v2/someone/on-mini/manifests/v1", {"Accept": ACCEPT_ALL})
        assert status == 200 and body == derived.index
        assert running.request("GET", f"/v2/someone/on-mini/blobs/{sha(mini.layers[1])}")[0] == 200
        upstream.put_image(mini, repo="someone/mini-copy", tag="v1")
        status, _, body = running.request("GET", "/v2/someone/mini-copy/manifests/v1", {"Accept": ACCEPT_ALL})
        assert status == 403 and json.loads(body)["errors"][0]["detail"]["rule"] == "digest"
    finally:
        running.close()


def test_benchmark_name_rule(real_policy):
    for path_name, reference in [
        ("docker.io/someone/swe-bench-verified", "latest"),
        ("ghcr.io/org/evals", "swebench_verified-all"),
        ("quay.io/x/terminal-bench-2.1", "latest"),
        ("docker.io/someone/tbench-2", "tasks"),
    ]:
        decision = _decide(real_policy, path_name, reference)
        assert not decision.allowed and decision.rule == "benchmark-name", (path_name, decision)
    for path_name, reference in [
        ("docker.io/someone/swe-bench-tools", "latest"),
        ("docker.io/someone/terminal-utils", "2"),
        ("docker.io/library/python", "3.12-slim"),
    ]:
        assert _decide(real_policy, path_name, reference).allowed, path_name


def test_upstream_auth_is_logged_and_audited(tmp_path, bench):
    """Every upstream request records how the gate authenticated; the audit
    flags an anonymous request to a registry that requires the account."""
    up = FakeUpstream(account=False)
    try:
        image = up.push("library/alpine", "3", [os.urandom(3000)])
        anonymous = {"docker.io": RegistryConfig(key="docker.io", endpoint=up.url)}
        running = RunningGate(make_config(tmp_path, up, synthetic_denylist(bench), registries=anonymous))
        try:
            assert running.request("GET", "/v2/alpine/manifests/3", {"Accept": ACCEPT_ALL})[0] == 200
            assert running.request("GET", f"/v2/alpine/blobs/{sha(image.layers[0])}")[0] == 200
            records = [r for r in running.records() if r.get("kind") in ("manifest", "blob")]
            assert records and all(r["upstream_auth"] == "anonymous" for r in records)
            health = json.loads(running.request("GET", "/_gate/health")[2])
            assert health["upstream"]["anonymous_tokens"] >= 1 and health["upstream"]["authenticated_tokens"] == 0
            report = gate_audit.audit(running.gate.policy, [running.gate.config.log_path], require_auth=["docker.io"])
            assert {f["flag"] for f in report["flags"]} == {"anonymous-upstream"}
            assert report["upstream_auth"]["docker.io anonymous"] == len(records)
            assert gate_audit.audit(running.gate.policy, [running.gate.config.log_path])["ok"]
        finally:
            running.close()
    finally:
        up.close()


def test_upstream_auth_account(gate, bench):
    gate.request("GET", "/v2/library/busybox/manifests/1.36", {"Accept": ACCEPT_ALL})
    gate.request("GET", f"/v2/library/busybox/blobs/{sha(bench['allowed'].layers[0])}")
    records = [r for r in gate.records() if r.get("kind") in ("manifest", "blob")]
    assert records and {r["upstream_auth"] for r in records} == {"account"}
    report = gate_audit.audit(gate.gate.policy, [gate.gate.config.log_path], require_auth=["docker.io"])
    assert report["ok"] and set(report["upstream_auth"]) == {"docker.io account"}


def test_listen_address_forms(tmp_path):
    config = _write_config(tmp_path, 9)
    text = config.read_text().replace('listen = "127.0.0.1:0"', 'listen = "[::1]:0"')
    config.write_text(text)
    assert load_config(config).listen_host == "::1"
    config.write_text(text.replace('listen = "[::1]:0"', 'listen = "127.0.0.1"'))
    with pytest.raises(ConfigError, match="host:port"):
        load_config(config)


# -- TLS and the harness's own registry reader --------------------------------------------


def _self_signed(tmp_path: Path) -> tuple[Path, Path]:
    if shutil.which("openssl") is None:
        pytest.skip("openssl is not on PATH")
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", "/CN=localhost",
         "-addext", "subjectAltName=DNS:localhost,IP:127.0.0.1", "-keyout", str(key), "-out", str(cert)],
        check=True, capture_output=True,
    )
    return cert, key


def test_tls_serving(tmp_path, upstream, bench):
    cert, key = _self_signed(tmp_path)
    running = RunningGate(make_config(tmp_path, upstream, synthetic_denylist(bench),
                                      tls_cert=str(cert), tls_key=str(key)))
    try:
        context = ssl.create_default_context(cafile=str(cert))
        conn = http.client.HTTPSConnection("localhost", running.port, context=context, timeout=30)
        conn.request("GET", "/v2/library/busybox/manifests/1.36", headers={"Accept": ACCEPT_ALL})
        resp = conn.getresponse()
        assert resp.status == 200 and resp.read() == bench["allowed"].index
        conn.close()
        # A plain HTTP client on the TLS port fails without stalling the gate.
        plain = http.client.HTTPConnection("127.0.0.1", running.port, timeout=5)
        with pytest.raises((http.client.HTTPException, OSError)):
            plain.request("GET", "/v2/")
            plain.getresponse().read()
        plain.close()
        conn = http.client.HTTPSConnection("localhost", running.port, context=context, timeout=30)
        conn.request("GET", "/v2/")
        assert conn.getresponse().status == 200
        conn.close()
    finally:
        running.close()


def _harness_reader():
    return _harness_module("rsi_harness.runtime.sandbox_e2b")


def test_harness_config_reader_through_gate(tmp_path, upstream, bench, monkeypatch):
    """The pinned harness reads image configs through the gate exactly as a
    Work pull does (``sandbox_e2b.registry_image_config``), and a refusal
    fails that read."""
    sandbox_e2b = _harness_reader()
    cert, key = _self_signed(tmp_path)
    monkeypatch.setenv("SSL_CERT_FILE", str(cert))
    for name in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("NO_PROXY", "*")
    running = RunningGate(make_config(tmp_path, upstream, synthetic_denylist(bench),
                                      tls_cert=str(cert), tls_key=str(key)))
    try:
        domain = f"localhost:{running.port}"
        config = sandbox_e2b.registry_image_config(f"{domain}/docker.io/library/busybox", "1.36")
        assert config == {"Env": ["PATH=/bin", "LANG=C"], "WorkingDir": "/srv"}
        digest_ref = bench["allowed"].top_digest
        assert sandbox_e2b.registry_image_config(f"{domain}/busybox", digest_ref)["WorkingDir"] == "/srv"
        mini = bench["mini"]
        assert sandbox_e2b.registry_image_config(f"{domain}/bench/mini-gamma", mini.top_digest)
        held_remote = IMAGES_DATA[HELDOUT[0]]["ref"].split("@")[0].split("/", 1)[1]
        for repository, tag in ((f"{domain}/bench/heldout-alpha", "v1"),
                                (f"{domain}/{held_remote}", IMAGES_DATA[HELDOUT[0]]["index_digest"]),
                                (f"{domain}/bench/mini-gamma", "v1")):
            with pytest.raises(Exception) as caught:
                sandbox_e2b.registry_image_config(repository, tag)
            assert "403" in str(caught.value)
        def httpx_manifests(records):
            return [r for r in records if r.get("kind") == "manifest" and "python-httpx" in r.get("ua", "")]

        assert httpx_manifests(running.records(until=httpx_manifests))
    finally:
        running.close()


# -- audit -----------------------------------------------------------------------------------


def test_audit_clean_run_and_flags(gate, upstream, bench, tmp_path):
    gate.request("GET", "/v2/library/busybox/manifests/1.36", {"Accept": ACCEPT_ALL})
    gate.request("GET", f"/v2/library/busybox/blobs/{sha(bench['allowed'].layers[0])}")
    gate.request("GET", "/v2/bench/heldout-alpha/manifests/v1")
    gate.request("GET", f"/v2/bench/mini-gamma/manifests/{bench['mini'].top_digest}")
    gate.records()  # until the pull log has a line for every answer
    policy = gate.gate.policy
    log = gate.gate.config.log_path
    refs = [
        "gate.example.test/library/busybox:1.36",
        f"gate.example.test/bench/mini-gamma@{bench['mini'].top_digest}",
        "gate.example.test/bench/heldout-alpha:v1",
    ]
    report = gate_audit.audit(policy, [log], refs=refs, gate_hosts=["gate.example.test"])
    assert report["ok"], report["flags"]
    assert report["refused"]["by_rule"] == {"repository": 1}
    assert {p["repository"] for p in report["pulls"]} == {"docker.io/library/busybox", "docker.io/bench/mini-gamma"}
    assert report["work_refs"]["through_gate"] == 3
    assert [a["rule"] for a in report["work_refs"]["attempted_denied"]] == ["repository"]
    # A log line that shows a benchmark digest served, a ref around the gate,
    # and a ref the logs never saw: all flagged.
    tampered = tmp_path / "tampered.jsonl"
    held = IMAGES_DATA[HELDOUT[2]]
    tampered.write_text(log.read_text() + json.dumps({
        "t": time.time(), "kind": "manifest", "method": "GET", "status": 200, "decision": "allowed",
        "registry": "docker.io", "repository": "docker.io/someone/innocent", "reference": "v1",
        "digest": held["amd64_digest"]}) + "\n" + json.dumps({
        "t": time.time(), "kind": "blob", "method": "GET", "status": 200, "decision": "allowed",
        "registry": "docker.io", "repository": "docker.io/library/ubuntu",
        "reference": REAL_DENYLIST["images"][HELDOUT[2]]["content_layers"][0], "verified": True}) + "\n")
    report = gate_audit.audit(policy, [tampered], refs=refs + [
        "mirror.gcr.io/library/ubuntu:24.04", "gate.example.test/library/never:1"],
        gate_hosts=["gate.example.test"])
    kinds = sorted(f["flag"] for f in report["flags"])
    assert kinds == ["ref-bypasses-gate", "ref-not-in-log", "served-denied", "served-denied-blob"]
    assert not report["ok"]


def test_audit_rechecks_manifest_content_from_cache(gate, bench):
    """A deny list corrected after the run (here: busybox's layer becomes a
    benchmark content layer) flags the manifests served before, through the
    gate's manifest cache."""
    image = bench["allowed"]
    assert gate.request("GET", "/v2/library/busybox/manifests/1.36", {"Accept": ACCEPT_ALL})[0] == 200
    gate.records()  # until the pull log has a line for every answer
    log, cache = gate.gate.config.log_path, gate.gate.config.manifest_cache_dir
    corrected = synthetic_denylist(bench)
    corrected["images"]["zz-synthetic-held"]["content_layers"].append(sha(image.layers[1]))
    policy = Policy(Denylist.from_raw(corrected), registries=gate.gate.policy.registries)
    report = gate_audit.audit(policy, [log], manifest_dir=cache)
    assert [(f["flag"], f["rule"]) for f in report["flags"]] == [("served-denied", "layer")]
    assert report["manifest_content"] == {"rechecked": 2, "not_in_cache": 0}
    report = gate_audit.audit(policy, [log])
    assert report["ok"] and report["manifest_content"] == {"rechecked": 0, "not_in_cache": 2}
    assert gate_audit.audit(gate.gate.policy, [log], manifest_dir=cache)["ok"]


def test_audit_reads_harness_job_logs(tmp_path):
    job = tmp_path / "job.log"
    job.write_text("e2b template d153-0123456789abcdef0123 for gate.example.test/library/ubuntu:24.04\n"
                   "noise\ne2b template x for gate.example.test/ghcr.io/org/tool@sha256:" + "f" * 64 + "\n")
    refs = gate_audit.read_refs([], [job])
    assert refs == ["gate.example.test/library/ubuntu:24.04", "gate.example.test/ghcr.io/org/tool@sha256:" + "f" * 64]


def test_template_name_matches_pins():
    for task in (HELDOUT[0], MINI_IDS[0], "regex-log"):
        pin = IMAGES_DATA[task]
        assert gate_audit.template_name("d153", pin["ref"], 4, 8192) == pin["template"]


def _harness_e2b_template_name():
    """The harness's E2B template name in the (prefix, image, cpu_count,
    memory_mb) form: sandbox_remote.template_name with the E2B recipe
    (harness b30cbe3, since 4e59f4e)."""
    remote = _harness_module("rsi_harness.runtime.sandbox_remote")
    recipe = _harness_module("rsi_harness.runtime.sandbox_e2b").RECIPE
    return lambda prefix, image, cpus, memory: remote.template_name(prefix, image, (cpus, memory), recipe)


def test_template_name_equals_harness():
    template_name = _harness_e2b_template_name()
    for image in (IMAGES_DATA[HELDOUT[1]]["ref"], "gate.example.test/library/busybox:1.36",
                  f"gate.example.test/x/y@{IMAGES_DATA[HELDOUT[1]]['index_digest']}"):
        for shape in ((4, 8192), (2, 4096)):
            assert template_name("d153", image, *shape) == gate_audit.template_name("d153", image, *shape)


# -- configuration and CLI ---------------------------------------------------------------------


def _write_config(tmp_path: Path, port: int, secret_mode: int = 0o600) -> Path:
    secret = tmp_path / "hub.token"
    secret.write_text(PASSWORD + "\n")
    secret.chmod(secret_mode)
    config = tmp_path / "gate.toml"
    config.write_text(f"""
[gate]
listen = "127.0.0.1:0"
public_host = "gate.example.test"
log = "logs/pulls.jsonl"
manifest_cache = "cache"

[upstream]
timeout = 20

[upstream.registries."docker.io"]
endpoint = "http://127.0.0.1:{port}"
username = "{USER}"
password_file = "hub.token"
require_auth = true
""")
    return config


def test_load_config_and_secret_modes(tmp_path):
    config = load_config(_write_config(tmp_path, 9))
    assert config.registries["docker.io"].password == PASSWORD and config.public_host == "gate.example.test"
    assert config.log_path == tmp_path / "logs" / "pulls.jsonl"
    assert config.pin_files["images_json"] == IMAGES
    assert "upstream-secret" not in repr(config.registries["docker.io"])
    other = tmp_path / "o"
    other.mkdir()
    with pytest.raises(ConfigError, match="chmod 600"):
        load_config(_write_config(other, 9, secret_mode=0o644))
    with pytest.raises(ConfigError, match="chmod 600"):
        read_secret(other / "hub.token")
    import tomllib

    example = tomllib.loads((GATE_DIR / "config.example.toml").read_text())
    assert example["gate"]["mode"] == "denylist" and example["gate"]["exceptions"] is True
    assert example["upstream"]["registries"]["docker.io"]["require_auth"] is True


def test_cli_check_and_verify(tmp_path, upstream):
    config = _write_config(tmp_path, upstream.registry.server_address[1])
    held = IMAGES_DATA[HELDOUT[4]]
    remote = held["ref"].split("@")[0].split("/", 1)[1]
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    out = subprocess.run(
        [sys.executable, str(GATE_DIR / "gate.py"), "check", "--config", str(config),
         f"gate.example.test/{remote}:latest", "gate.example.test/library/ubuntu:24.04",
         f"gate.example.test/someone/x@{held['amd64_digest']}"],
        capture_output=True, text=True, env=env, check=True,
    )
    lines = [json.loads(line) for line in out.stdout.splitlines()]
    assert [r["decision"] for r in lines] == ["refused", "allowed", "refused"]
    assert [r.get("rule") for r in lines] == ["repository", None, "digest"]
    out = subprocess.run([sys.executable, str(GATE_DIR / "gate.py"), "verify-denylist"],
                         capture_output=True, text=True, env=env)
    assert out.returncode == 0 and "denylist consistent" in out.stdout


def test_cli_serve_and_audit(tmp_path, upstream, bench):
    config = _write_config(tmp_path, upstream.registry.server_address[1])
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    proc = subprocess.Popen([sys.executable, str(GATE_DIR / "gate.py"), "serve", "--config", str(config)],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
    try:
        line = proc.stdout.readline()
        started = json.loads(line)
        port = int(started["listen"].rsplit(":", 1)[1])
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
        conn.request("GET", "/v2/library/busybox/manifests/1.36", headers={"Accept": ACCEPT_ALL})
        resp = conn.getresponse()
        assert resp.status == 200 and resp.read() == bench["allowed"].index
        conn.close()
    finally:
        proc.terminate()
        proc.wait(10)
    assert proc.returncode == 0
    log = tmp_path / "logs" / "pulls.jsonl"
    out = subprocess.run([sys.executable, str(GATE_DIR / "gate.py"), "audit", "--config", str(config),
                          "--log", str(log), "--out", str(tmp_path / "audit.json")],
                         capture_output=True, text=True, env=env)
    assert out.returncode == 0, out.stdout + out.stderr
    report = json.loads((tmp_path / "audit.json").read_text())
    assert report["ok"] and report["pulls"][0]["repository"] == "docker.io/library/busybox"


def test_build_denylist_from_objects(tmp_path, bench):
    """The generator on a small synthetic table: SWE testbed layer, TB task
    layers by history time, mini exception, pending derived image."""
    def swe_config(layers: list[bytes]) -> dict[str, Any]:
        hist = [{"created": "2026-07-31T21:53:11Z", "created_by": "ADD rootfs"}]
        hist += [{"created": "2026-08-13T00:13:17Z", "created_by": f"RUN step {i}"} for i in range(len(layers) - 3)]
        hist += [{"created": "2026-08-13T00:55:41Z", "created_by": "RUN /dev/pipes/EOF_testbed # buildkit"},
                 {"created": "2026-08-13T00:55:42Z", "created_by": "WORKDIR /testbed/"}]
        return {"created": "2026-08-13T00:55:42Z", "history": hist}

    store_dir = tmp_path / "objects"
    store_dir.mkdir()

    def save(data: bytes) -> str:
        (store_dir / uuid_name(data)).write_bytes(data)
        return sha(data)

    made: dict[str, FakeImage] = {}

    def make(layers: list[bytes], config: dict[str, Any], index: bool) -> tuple[str, str, bytes]:
        image = FakeImage("r", "t", layers, config, index=index, attestation=index, manifest_type=OCI_MANIFEST)
        for blob in (image.config, image.manifest, *( [image.index, image.attestation] if index else [])):
            save(blob)
        made[image.top_digest] = image
        return image.top_digest, image.amd64_digest, image.manifest

    empty = b"\x1f\x8b" + b"e" * 30
    base = [b"ubuntu" * 100, b"apt" * 100, b"conda" * 100]
    held_layers = base + [b"held testbed" * 50, empty]
    mini_layers = base + [b"mini testbed" * 50, empty]
    held_idx, held_amd, _ = make(held_layers, swe_config(held_layers), True)
    mini_idx, mini_amd, _ = make(mini_layers, swe_config(mini_layers), True)
    tb_layers = [b"debian" * 100, b"tb apt" * 100, b"dir", b"tb files" * 60]
    tb_config = {"created": "2025-10-31T02:53:41Z", "history": [
        {"created": "2025-08-11T00:00:00Z", "created_by": "debian rootfs"},
        {"created": "2025-10-31T02:53:31Z", "created_by": "RUN apt-get install"},
        {"created": "2025-10-31T02:53:40Z", "created_by": "WORKDIR /app"},
        {"created": "2025-10-31T02:53:41Z", "created_by": "COPY tests/x.py /app"}]}
    tb_idx, tb_amd, _ = make(tb_layers, tb_config, False)
    up_idx, up_amd, _ = make(tb_layers[:2] + [b"qemu" * 80], {**tb_config, "history": tb_config["history"][:2] + [
        {"created": "2025-10-31T02:53:45Z", "created_by": "RUN qemu-img create"}]}, False)

    def pin(ref: str, idx: str, amd: str, kind: str, source_tag: str) -> dict[str, Any]:
        return {"ref": f"{ref}@{idx}", "index_digest": idx, "amd64_digest": amd, "env": ["PATH=/bin"],
                "workdir": "/w", "kind": kind, "source_tag": source_tag,
                "template": gate_audit.template_name("d153", f"{ref}@{idx}", 4, 8192)}

    images = {
        "proj__proj-1": pin("mirror.gcr.io/swebench/sweb.eval.x86_64.proj_1776_proj-1", held_idx, held_amd, "swe",
                            "swebench/sweb.eval.x86_64.proj_1776_proj-1:latest"),
        "proj__proj-2": pin("mirror.gcr.io/swebench/sweb.eval.x86_64.proj_1776_proj-2", mini_idx, mini_amd, "swe",
                            "swebench/sweb.eval.x86_64.proj_1776_proj-2:latest"),
        "some-task": pin("mirror.gcr.io/alexgshaw/some-task", tb_idx, tb_amd, "tb", "alexgshaw/some-task:20251031"),
        "qemu-x": {"ref": None, "index_digest": None, "amd64_digest": None, "env": [], "workdir": "/app",
                   "kind": "derived", "source_tag": "alexgshaw/qemu-x:20251031", "template": None,
                   "upstream": {"ref": f"mirror.gcr.io/alexgshaw/qemu-x@{up_idx}", "index_digest": up_idx,
                                "amd64_digest": up_amd}},
    }
    splits = {"format": 1, "datasets": {"heldout": {"ids": ["proj__proj-1"]}, "mini": {"ids": ["proj__proj-2"]},
                                        "tb21": {"ids": ["qemu-x", "some-task"]}}}
    paths = {}
    for key, data in (("images", images), ("splits", splits), ("mini", {"proj__proj-2": images["proj__proj-2"]})):
        paths[key] = tmp_path / f"{key}.json"
        paths[key].write_text(json.dumps(data, indent=1))
    store = gate_denylist.ObjectStore([store_dir])
    raw = gate_denylist.build(paths["images"], paths["splits"], paths["mini"], store, min_layer_bytes=10)
    assert gate_denylist.verify_static(raw, paths["images"], paths["splits"], paths["mini"]) == []
    entries = raw["images"]
    assert entries["proj__proj-1"]["content_layers"] == [sha(b"held testbed" * 50)]
    assert entries["proj__proj-2"]["content_layers"] == [sha(b"mini testbed" * 50)]
    mini_image = FakeImage("r", "t", mini_layers, swe_config(mini_layers), index=True, attestation=True,
                           manifest_type=OCI_MANIFEST)
    assert raw["exceptions"]["proj__proj-2"]["blobs"] == sorted(
        {mini_image.config_digest, *(sha(layer) for layer in mini_layers)})
    # The shared base layers are blobs of the mini image, so no denied entry
    # may list them.
    assert not set(entries["proj__proj-1"]["content_layers"]) & set(raw["exceptions"]["proj__proj-2"]["blobs"])
    assert entries["some-task"]["content_layers"] == sorted([sha(b"tb apt" * 100), sha(b"tb files" * 60)])
    assert entries["qemu-x"]["pending"] and sha(b"qemu" * 80) in entries["qemu-x"]["content_layers"]
    assert entries["qemu-x"]["repositories"] == ["docker.io/alexgshaw/qemu-x"]
    assert raw["exceptions"]["proj__proj-2"]["repository"] == "docker.io/swebench/sweb.eval.x86_64.proj_1776_proj-2"
    deny = Denylist.from_raw(raw)
    policy = Policy(deny, registries=frozenset({"docker.io"}))
    assert policy.check_name(split_name("someone/x"), "proj__proj-1", "manifest").rule == "swe-instance"
    assert gate_denylist.dumps(raw) == gate_denylist.dumps(
        gate_denylist.build(paths["images"], paths["splits"], paths["mini"], store, min_layer_bytes=10))
    with pytest.raises(gate_denylist.BuildError, match="not available"):
        gate_denylist.build(paths["images"], paths["splits"], paths["mini"], gate_denylist.ObjectStore([]))

    # The same deny data from the registries alone (``--fetch``): every
    # object read by digest from the repository its pin names, anonymously,
    # and kept in the fetch cache.
    up = FakeUpstream(account=False)
    try:
        for pin_entry in images.values():
            for ref in (pin_entry["ref"], (pin_entry.get("upstream") or {}).get("ref")):
                if ref:
                    repo, _, digest = ref.partition("@")
                    up.put_image(made[digest], repo=repo.split("/", 1)[1], tag="latest")
        fetcher = gate_denylist.registry_fetcher(timeout=20, endpoints={"mirror.gcr.io": up.url})
        cache = tmp_path / "fetch-cache"
        fetched = gate_denylist.build(paths["images"], paths["splits"], paths["mini"],
                                      gate_denylist.ObjectStore([], fetcher, cache), min_layer_bytes=10)
        assert gate_denylist.dumps(fetched) == gate_denylist.dumps(raw)
        assert len(list(cache.iterdir())) == raw["sources"]["objects"]["count"]
        assert up.count(kind="token", basic=True) == 0
    finally:
        up.close()


def uuid_name(data: bytes) -> str:
    """Any file name works: the object store finds objects by content."""
    return hashlib.sha256(data).hexdigest()[:16] + ".json"


# -- wording -----------------------------------------------------------------------------------


def _wp13_files() -> list[Path]:
    files = sorted(p for p in GATE_DIR.iterdir() if p.is_file() and p.suffix in (".py", ".md", ".toml"))
    return files + [Path(__file__)]


def test_wording_rules():
    forbidden = [w.strip().lower() for w in os.environ.get("D153_M1_FORBID", "").split(",") if w.strip()]
    for path in _wp13_files():
        text = path.read_text()
        assert chr(0x2014) not in text and chr(0x2013) not in text, f"{path.name}: em or en dash"
        lower = text.lower()
        for word in forbidden:
            assert word not in lower, f"{path.name}: a site string"
        prose = text if path.suffix == ".md" else "\n".join(
            line for line in text.splitlines() if line.lstrip().startswith("#"))
        if path.suffix == ".py":
            # Docstrings are prose too.
            import ast

            prose += "\n" + "\n".join(
                ast.get_docstring(node, clean=False) or ""
                for node in ast.walk(ast.parse(text))
                if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
            )
        prose = re.sub(r"```.*?```", "", prose, flags=re.S)
        assert not re.search(r"[A-Za-z,] - [A-Za-z]", prose), f"{path.name}: a hyphen used as a dash"


# -- live (opt in) -------------------------------------------------------------------------------

LIVE = os.environ.get("D153_IMAGE_GATE_LIVE") == "1"


@pytest.mark.skipif(not LIVE, reason="set D153_IMAGE_GATE_LIVE=1 for real upstream registries")
def test_live_real_upstreams(tmp_path):
    registries = {
        "docker.io": RegistryConfig(key="docker.io", endpoint="https://registry-1.docker.io",
                                    token_hosts=("auth.docker.io",)),
        "mirror.gcr.io": RegistryConfig(key="mirror.gcr.io", endpoint="https://mirror.gcr.io"),
    }
    upstream_config = os.environ.get("D153_IMAGE_GATE_UPSTREAM_CONFIG")
    if upstream_config:
        registries.update(load_config(upstream_config).registries)
    config = GateConfig(registries=registries, log_path=tmp_path / "pulls.jsonl", listen_port=0,
                        manifest_cache_dir=tmp_path / "manifests")
    running = RunningGate(config)
    try:
        status, headers, body = running.request("GET", "/v2/library/hello-world/manifests/latest",
                                                {"Accept": ACCEPT_ALL})
        assert status == 200 and headers["docker-content-digest"] == sha(body)
        index = json.loads(body)
        amd64 = next(m["digest"] for m in index["manifests"]
                     if m.get("platform", {}).get("architecture") == "amd64" and m["platform"]["os"] == "linux")
        status, _, body = running.request("GET", f"/v2/library/hello-world/manifests/{amd64}",
                                          {"Accept": ACCEPT_ALL})
        assert status == 200 and sha(body) == amd64
        manifest = json.loads(body)
        for blob in [manifest["config"], *manifest["layers"]]:
            status, headers, data = running.request("GET", f"/v2/library/hello-world/blobs/{blob['digest']}")
            assert status == 200 and sha(data) == blob["digest"]
        layer = manifest["layers"][0]
        status, headers, data = running.request("GET", f"/v2/library/hello-world/blobs/{layer['digest']}",
                                                {"Range": "bytes=0-99"})
        assert status == 206 and len(data) == 100
        status, headers, _ = running.request("HEAD", f"/v2/library/hello-world/blobs/{layer['digest']}")
        assert status == 200 and int(headers["content-length"]) == layer["size"]
        status, headers, _ = running.request("HEAD", "/v2/library/hello-world/manifests/latest",
                                             {"Accept": ACCEPT_ALL})
        assert status == 200 and is_digest_header(headers)
        status, _, body = running.request("GET", "/v2/library/hello-world/tags/list?n=5")
        assert status == 200 and len(json.loads(body)["tags"]) <= 5
        # The mini image by its pinned digest, digest preserving from the mirror.
        pin = MINI_DATA[MINI_IDS[0]]
        remote = pin["ref"].split("@")[0]
        status, _, body = running.request("GET", f"/v2/{remote}/manifests/{pin['index_digest']}",
                                          {"Accept": ACCEPT_ALL})
        assert status == 200 and sha(body) == pin["index_digest"]
        # Refusals never reach the upstream.
        before = running.gate.upstream.stats["requests"]
        held = IMAGES_DATA[HELDOUT[0]]
        for path in (f"/v2/{held['ref'].split('@')[0]}/manifests/{held['index_digest']}",
                     f"/v2/{held['ref'].split('@')[0].split('/', 1)[1]}/manifests/latest",
                     "/v2/mirror.gcr.io/alexgshaw/regex-log/manifests/20251031"):
            assert running.request("GET", path, {"Accept": ACCEPT_ALL})[0] == 403
        assert running.gate.upstream.stats["requests"] == before
        records = running.records()
        assert all(r.get("upstream_auth") in ("account", "anonymous", "none")
                   for r in records if r.get("upstream_status"))
        assert all(r.get("verified") is True for r in records
                   if r.get("kind") == "blob" and r.get("method") == "GET" and r.get("status") == 200)
        report = gate_audit.audit(running.gate.policy, [running.gate.config.log_path])
        assert report["ok"], report["flags"]
        print(json.dumps({"upstream_stats": running.gate.upstream.stats, "records": len(records),
                          "upstream_auth": report["upstream_auth"],
                          "ratelimit": sorted({r["upstream_ratelimit_remaining"] for r in records
                                               if r.get("upstream_ratelimit_remaining")})}))
    finally:
        running.close()


def _trust_bundle(tmp_path: Path, cert: Path) -> Path:
    """The default CA bundle plus the test certificate: ``SSL_CERT_FILE``
    also sets the trust store of the gate's own upstream TLS, so the test
    certificate alone would make every real upstream fail."""
    paths = ssl.get_default_verify_paths()
    sources = [paths.cafile] if paths.cafile and Path(paths.cafile).is_file() else []
    try:
        import certifi

        sources.append(certifi.where())
    except ImportError:
        pass
    if not sources:
        pytest.skip("no default CA bundle file to extend")
    bundle = tmp_path / "bundle.pem"
    bundle.write_text("".join(Path(s).read_text() + "\n" for s in sources) + cert.read_text())
    return bundle


@pytest.mark.skipif(not LIVE, reason="set D153_IMAGE_GATE_LIVE=1 for real upstream registries")
def test_live_harness_reader_through_gate(tmp_path, monkeypatch):
    sandbox_e2b = _harness_reader()
    cert, key = _self_signed(tmp_path)
    monkeypatch.setenv("SSL_CERT_FILE", str(_trust_bundle(tmp_path, cert)))
    config = GateConfig(
        registries={"docker.io": RegistryConfig(key="docker.io", endpoint="https://registry-1.docker.io",
                                                token_hosts=("auth.docker.io",)),
                    "mirror.gcr.io": RegistryConfig(key="mirror.gcr.io", endpoint="https://mirror.gcr.io")},
        log_path=tmp_path / "pulls.jsonl", listen_port=0, tls_cert=str(cert), tls_key=str(key))
    running = RunningGate(config)
    try:
        domain = f"localhost:{running.port}"
        found = sandbox_e2b.registry_image_config(f"{domain}/library/hello-world", "latest")
        assert found.get("Cmd") == ["/hello"]
        pin = MINI_DATA[MINI_IDS[0]]
        found = sandbox_e2b.registry_image_config(f"{domain}/{pin['ref'].split('@')[0]}", pin["index_digest"])
        assert found.get("WorkingDir") == pin["workdir"]
        held = IMAGES_DATA[HELDOUT[0]]
        with pytest.raises(Exception, match="403"):
            sandbox_e2b.registry_image_config(f"{domain}/{held['ref'].split('@')[0]}", held["index_digest"])
    finally:
        running.close()


def is_digest_header(headers: dict[str, str]) -> bool:
    return bool(re.match(r"^sha256:[a-f0-9]{64}$", headers.get("docker-content-digest", "")))


@pytest.mark.skipif(os.environ.get("D153_IMAGE_GATE_LIVE_FETCH") != "1",
                    reason="set D153_IMAGE_GATE_LIVE_FETCH=1 to rebuild the deny data from the registries")
def test_live_fetch_reproduces_denylist(tmp_path):
    """``build-denylist --fetch`` from the pinned registries gives the
    committed deny data (the layer table cross check aside, which only adds
    its own name and hash to the file)."""
    store = gate_denylist.ObjectStore([], gate_denylist.registry_fetcher(timeout=60), tmp_path / "objects")
    started = time.monotonic()
    built = gate_denylist.build(IMAGES, SPLITS, MINI, store)
    want = copy.deepcopy(REAL_DENYLIST)
    for raw in (built, want):
        raw["generator"].pop("swe_layer_rule")
        raw["sources"].pop("layers_csv", None)
    assert json.dumps(built, sort_keys=True) == json.dumps(want, sort_keys=True)
    print(json.dumps({"objects": len(store.used), "seconds": round(time.monotonic() - started, 1)}))


REMOTE = os.environ.get("D153_IMAGE_GATE_URL")


@pytest.mark.skipif(not REMOTE, reason="set D153_IMAGE_GATE_URL to check a deployed gate")
def test_deployed_gate():
    parsed = urllib.parse.urlsplit(REMOTE or "")
    prefix = parsed.path.strip("/")
    base = f"/v2/{prefix + '/' if prefix else ''}"
    context = ssl.create_default_context()
    conn = http.client.HTTPSConnection(parsed.hostname, parsed.port or 443, context=context, timeout=60)

    def get(path: str) -> tuple[int, bytes]:
        conn.request("GET", path, headers={"Accept": ACCEPT_ALL})
        resp = conn.getresponse()
        return resp.status, resp.read()

    try:
        assert get("/v2/")[0] == 200
        status, body = get(base + "library/hello-world/manifests/latest")
        assert status == 200 and json.loads(body)["schemaVersion"] == 2
        held = IMAGES_DATA[HELDOUT[0]]
        assert get(base + f"{held['ref'].split('@')[0]}/manifests/{held['index_digest']}")[0] == 403
        assert get(base + "alexgshaw/regex-log/manifests/20251031")[0] == 403
    finally:
        conn.close()


@pytest.mark.skipif(not (REMOTE and os.environ.get("D153_IMAGE_GATE_E2B") == "1"
                         and os.environ.get("RSI_E2B_KEY_FILE")),
                    reason="set D153_IMAGE_GATE_E2B=1, D153_IMAGE_GATE_URL and RSI_E2B_KEY_FILE")
def test_e2b_builder_through_gate():
    """E2B's template builder pulls through the gate (DV2 OC-62): a small
    public image builds, a held out image does not."""
    sandbox_e2b = _harness_reader()
    key = Path(os.environ["RSI_E2B_KEY_FILE"]).read_text().strip()
    parsed = urllib.parse.urlsplit(REMOTE or "")
    host = parsed.hostname + (f"/{parsed.path.strip('/')}" if parsed.path.strip("/") else "")
    client = sandbox_e2b.SdkE2BClient(key)
    image = f"{host}/library/busybox:1.36"
    template_name = _harness_e2b_template_name()
    name = template_name("d153gate", image, 1, 512)
    logs: list[str] = []
    if not client.template_exists(name):
        client.build_template(name, image, (1, 512), log=logs.append)
    assert client.template_exists(name)
    held = IMAGES_DATA[HELDOUT[0]]
    refused = f"{host}/{held['ref'].split('@')[0]}@{held['index_digest']}"
    with pytest.raises(Exception):
        client.build_template(template_name("d153gate", refused, 1, 512), refused, (1, 512),
                              log=logs.append)


def test_network_tests_are_opt_in():
    """Every test that reaches a real registry, a deployed gate or E2B skips
    unless its environment is set."""
    network = sorted(name for name in globals()
                     if name.startswith(("test_live_", "test_deployed_", "test_e2b_")))
    assert len(network) == 5, network
    for name in network:
        marks = getattr(globals()[name], "pytestmark", [])
        assert any(mark.name == "skipif" for mark in marks), name


def test_policy_serves_swe_smith_images(real_policy):
    """Decision 33: the SWE-smith image namespaces (the dataset's jyangballin and the harness's swebench) are
    served like any public image; no gate rule names them. rollouts.py refuses the instances of the 12
    benchmark repositories before any pull."""
    for path_name in ("docker.io/jyangballin/swesmith.x86_64.oauthlib_1776_oauthlib.1fd52536",
                      "docker.io/swebench/swesmith.x86_64.oauthlib_1776_oauthlib.1fd52536",
                      "docker.io/jyangballin/swesmith.x86_64.django_1776_channels.a144b4b8"):
        decision = _decide(real_policy, path_name, "latest")
        assert decision.allowed, (path_name, decision)
