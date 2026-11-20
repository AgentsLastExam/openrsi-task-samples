"""The gate: a pull only OCI distribution endpoint in front of upstream
registries (standard library only).

Served: ``GET /v2/`` (ping), ``GET``/``HEAD`` of ``/v2/<name>/manifests/<ref>``
and ``/v2/<name>/blobs/<digest>`` (single range requests included) and
``GET /v2/<name>/tags/list``. Every write method answers 405 UNSUPPORTED.

Digest preservation: manifests are served as the exact upstream bytes with
their upstream media type and ``Docker-Content-Digest`` equal to the sha256
of those bytes; a digest reference must hash to itself. A full blob GET
streams the upstream bytes while hashing them and holds the last chunk back
until the hash equals the requested digest; on a mismatch the connection is
closed short of the announced length, so no client ever receives a complete
body that does not match its digest.

Every request is one JSON line in the pull log (see ``audit.py``).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import socket
import ssl
import threading
import time
import uuid
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from .config import GateConfig
from .policy import Decision, Denylist, Policy
from .refs import TAG_RE, Name, RefError, is_digest, split_name
from .upstream import UpstreamClient, UpstreamError

API_VERSION = ("Docker-Distribution-API-Version", "registry/2.0")
MANIFEST_TYPES = ", ".join(
    (
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    )
)
CHUNK = 1 << 20
PATH_RE = re.compile(r"^/v2/(?P<name>.+?)/(?P<kind>manifests|blobs)/(?P<ref>[^/]+)$")
TAGS_RE = re.compile(r"^/v2/(?P<name>.+?)/tags/list$")
UPLOAD_RE = re.compile(r"^/v2/.+/blobs/uploads(?:/.*)?$")
RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")


class ClientGone(Exception):
    """The client closed the connection while the gate was writing."""


class PullLog:
    """Append only JSON lines, one per request, flushed per line."""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._lock = threading.Lock()
        self._handle = open(path, "a", encoding="utf-8")

    def write(self, record: dict[str, Any]) -> None:
        line = json.dumps(record, sort_keys=True, separators=(",", ":"))
        with self._lock:
            self._handle.write(line + "\n")
            self._handle.flush()

    def close(self) -> None:
        with self._lock:
            try:
                os.fsync(self._handle.fileno())
            finally:
                self._handle.close()


class ManifestCache:
    """Manifests by digest (immutable), in memory and optionally on disk.
    Every entry is checked against its digest on write and on read.

    The bytes of a digest are the same in every repository, but whether a
    repository holds that digest is not: ``knows`` records the
    ``(registry/repository, digest)`` pairs the upstream confirmed, so the
    gate never answers for a repository that does not have the manifest."""

    def __init__(self, directory: Path | None, entries: int = 4096, scopes: int = 1 << 18) -> None:
        self.directory = directory
        if directory is not None:
            directory.mkdir(parents=True, exist_ok=True)
        self.entries = entries
        self._memory: OrderedDict[str, tuple[bytes, str]] = OrderedDict()
        self._scopes: OrderedDict[tuple[str, str], None] = OrderedDict()
        self._scope_limit = scopes
        self._lock = threading.Lock()

    def knows(self, scope: str, digest: str) -> bool:
        with self._lock:
            return (scope, digest) in self._scopes

    def learn(self, scope: str, digest: str) -> None:
        with self._lock:
            self._scopes[(scope, digest)] = None
            self._scopes.move_to_end((scope, digest))
            while len(self._scopes) > self._scope_limit:
                self._scopes.popitem(last=False)

    @staticmethod
    def _ok(digest: str, body: bytes) -> bool:
        return "sha256:" + hashlib.sha256(body).hexdigest() == digest

    def get(self, digest: str) -> tuple[bytes, str] | None:
        with self._lock:
            found = self._memory.get(digest)
            if found is not None:
                self._memory.move_to_end(digest)
                return found
        if self.directory is None:
            return None
        hexd = digest.split(":", 1)[1]
        body_path = self.directory / hexd
        type_path = self.directory / (hexd + ".type")
        try:
            body = body_path.read_bytes()
            media_type = type_path.read_text().strip()
        except OSError:
            return None
        if not self._ok(digest, body):
            return None
        self._remember(digest, body, media_type)
        return body, media_type

    def put(self, digest: str, body: bytes, media_type: str) -> None:
        if not self._ok(digest, body):
            raise ValueError("manifest body does not match its digest")
        self._remember(digest, body, media_type)
        if self.directory is not None:
            hexd = digest.split(":", 1)[1]
            tmp = self.directory / f".{hexd}.{uuid.uuid4().hex}"
            tmp.write_bytes(body)
            os.replace(tmp, self.directory / hexd)
            (self.directory / (hexd + ".type")).write_text(media_type + "\n")

    def _remember(self, digest: str, body: bytes, media_type: str) -> None:
        with self._lock:
            self._memory[digest] = (body, media_type)
            self._memory.move_to_end(digest)
            while len(self._memory) > self.entries:
                self._memory.popitem(last=False)


def _media_type(body: bytes, header: str | None) -> str:
    if header:
        return header.split(";", 1)[0].strip()
    try:
        value = json.loads(body).get("mediaType")
    except (ValueError, AttributeError):
        value = None
    return value or "application/vnd.docker.distribution.manifest.v2+json"


def upstream_accept(reference: str, client_accept: str) -> str:
    """The Accept header the gate sends upstream. A tag resolves with the
    client's own Accept (content negotiation picks what the client can
    read); a digest names fixed bytes, so every manifest type is accepted
    (some registries answer 404 for a digest whose type was not listed)."""
    if not is_digest(reference):
        return client_accept
    seen: list[str] = []
    for part in [*client_accept.split(","), *MANIFEST_TYPES.split(",")]:
        part = part.strip()
        if part and part not in seen:
            seen.append(part)
    return ", ".join(seen)


def _upstream_failure(status: int, kind: str, registry: str) -> UpstreamError:
    if status == 404:
        code = {"manifest": "MANIFEST_UNKNOWN", "blob": "BLOB_UNKNOWN"}.get(kind, "NAME_UNKNOWN")
        return UpstreamError(404, code, f"not found upstream at {registry}")
    if status == 429:
        return UpstreamError(429, "TOOMANYREQUESTS", f"upstream {registry} rate limited the gate")
    if status in (401, 403):
        return UpstreamError(403, "DENIED", f"upstream {registry} refused access ({status})")
    return UpstreamError(502, "UNAVAILABLE", f"upstream {registry} answered {status}")


class Gate:
    """Policy, upstream client, log and cache of one gate instance."""

    def __init__(self, config: GateConfig, *, upstream: UpstreamClient | None = None) -> None:
        self.config = config
        self.denylist = Denylist.load(config.denylist)
        if not config.skip_pin_check:
            self.denylist.check_sources(config.pin_files)
        self.policy = Policy(
            denylist=self.denylist,
            registries=frozenset(config.registries),
            mode=config.mode,
            allow=config.allow,
            exceptions=config.exceptions,
            extra_deny_globs=config.extra_deny_globs,
        )
        self.upstream = upstream or UpstreamClient(
            config.registries,
            timeout=config.upstream_timeout,
            proxy=config.upstream_proxy,
            max_connections=config.max_connections,
        )
        self.log = PullLog(config.log_path)
        self.cache = ManifestCache(config.manifest_cache_dir)
        self.started = time.time()

    # -- manifests -------------------------------------------------------------------

    def resolve_manifest(self, name: Name, reference: str, accept: str, rec: dict[str, Any]) -> tuple[bytes, str, str]:
        """(body, media type, digest) of ``reference`` in ``name``, from the
        cache or upstream.

        A tag resolves with an upstream ``HEAD`` first (Docker Hub does not
        count ``HEAD`` against pull limits); a cached digest is served only
        for a repository the upstream confirmed to hold it (once per
        repository and digest, with a ``HEAD``). Only a cache miss costs an
        upstream ``GET``.
        """
        path = f"/v2/{name.remote}/manifests/{reference}"
        limit = self.config.max_manifest_bytes
        scope = name.upstream_name
        accept = upstream_accept(reference, accept)
        if is_digest(reference):
            cached = self.cache.get(reference)
            if cached is not None:
                if self.cache.knows(scope, reference):
                    rec["cache"] = "hit"
                    return cached[0], cached[1], reference
                resp = self.upstream.open(name.registry, "HEAD", path, {"Accept": accept}, repository=name.remote)
                with resp:
                    rec["upstream_head"] = resp.status
                    rec["upstream_auth"] = resp.auth
                if resp.status == 200:
                    self.cache.learn(scope, reference)
                    rec["cache"] = "hit"
                    return cached[0], cached[1], reference
                if resp.status in (404, 429):
                    raise _upstream_failure(resp.status, "manifest", name.registry)
        else:
            resp = self.upstream.open(name.registry, "HEAD", path, {"Accept": accept}, repository=name.remote)
            with resp:
                rec["upstream_head"] = resp.status
                rec["upstream_auth"] = resp.auth
                head_digest = resp.header("docker-content-digest")
            if resp.status == 200 and head_digest and is_digest(head_digest):
                cached = self.cache.get(head_digest)
                if cached is not None:
                    self.cache.learn(scope, head_digest)
                    rec["cache"] = "hit"
                    return cached[0], cached[1], head_digest
            elif resp.status in (404, 429):
                raise _upstream_failure(resp.status, "manifest", name.registry)
        resp = self.upstream.open(name.registry, "GET", path, {"Accept": accept}, repository=name.remote)
        with resp:
            rec["upstream_status"] = resp.status
            rec["upstream_auth"] = resp.auth
            remaining = resp.header("ratelimit-remaining")
            if remaining:
                rec["upstream_ratelimit_remaining"] = remaining
            if resp.status != 200:
                raise _upstream_failure(resp.status, "manifest", name.registry)
            body = resp.read_all(limit)
            header_digest = resp.header("docker-content-digest")
            media_type = _media_type(body, resp.header("content-type"))
        digest = "sha256:" + hashlib.sha256(body).hexdigest()
        if is_digest(reference) and digest != reference:
            raise UpstreamError(502, "DIGEST_INVALID", "upstream manifest does not match the requested digest")
        if header_digest and is_digest(header_digest) and header_digest != digest:
            raise UpstreamError(502, "DIGEST_INVALID", "upstream manifest does not match its announced digest")
        rec["cache"] = "miss"
        self.cache.put(digest, body, media_type)
        self.cache.learn(scope, digest)
        return body, media_type, digest


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "d153-image-gate/1"
    sys_version = ""
    timeout = 300
    gate: Gate  # set on the subclass made by make_server

    # Silence the default stderr access log; the pull log is the record.
    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def do_GET(self) -> None:
        self._dispatch()

    def do_HEAD(self) -> None:
        self._dispatch()

    def do_POST(self) -> None:
        self._dispatch()

    def do_PUT(self) -> None:
        self._dispatch()

    def do_PATCH(self) -> None:
        self._dispatch()

    def do_DELETE(self) -> None:
        self._dispatch()

    # -- plumbing ----------------------------------------------------------------------

    def _client(self) -> str:
        if self.gate.config.trust_forwarded:
            for header in ("CF-Connecting-IP", "X-Forwarded-For", "X-Real-IP"):
                value = self.headers.get(header)
                if value:
                    return value.split(",")[0].strip()
        return str(self.client_address[0])

    def _redacted_path(self) -> str:
        key = self.gate.config.path_key
        path = self.path.split("?", 1)[0]
        if key and path.startswith(f"/v2/{key}/"):
            return "/v2/<key>/" + path[len(f"/v2/{key}/"):]
        return path

    def _headers(self, status: int, headers: list[tuple[str, str]]) -> None:
        self._headers_sent = True
        self.send_response(status)
        self.send_header(*API_VERSION)
        for key, value in headers:
            self.send_header(key, value)
        self.end_headers()

    def _write(self, data: bytes) -> None:
        if not data:
            return
        try:
            if getattr(self, "_chunked", False):
                self.wfile.write(f"{len(data):x}\r\n".encode() + data + b"\r\n")
            else:
                self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError, ssl.SSLError, socket.timeout) as error:
            self.close_connection = True
            raise ClientGone(str(error)) from None

    def _error(self, status: int, code: str, message: str, detail: dict[str, Any] | None = None,
               headers: list[tuple[str, str]] | None = None) -> None:
        if self._headers_sent:
            # A failure after the status line went out: the response cannot
            # change any more, so end it short and close the connection.
            self._rec["error_after_headers"] = code
            self._abort()
            return
        body = json.dumps(
            {"errors": [{"code": code, "message": message, "detail": detail or {}}]}
        ).encode()
        self._chunked = False
        self._headers(
            status,
            [("Content-Type", "application/json"), ("Content-Length", str(len(body)))] + (headers or []),
        )
        if self.command != "HEAD":
            self._write(body)
        self._rec["status"] = status
        self._rec["error"] = code

    def _abort(self) -> None:
        self.close_connection = True
        try:
            self.wfile.flush()
            self.connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def _refuse(self, decision: Decision) -> None:
        detail = {"rule": decision.rule}
        message = f"refused by the image gate: {decision.reason}"
        self._error(403, "DENIED", message, detail)

    def _dispatch(self) -> None:
        start = time.monotonic()
        self._chunked = False
        self._headers_sent = False
        self._rec: dict[str, Any] = {
            "t": round(time.time(), 3),
            "id": uuid.uuid4().hex[:16],
            "method": self.command,
            "path": self._redacted_path(),
            "client": self._client(),
            "ua": (self.headers.get("User-Agent") or "")[:200],
        }
        try:
            self._route()
        except ClientGone as error:
            self._rec["client_aborted"] = str(error)[:200]
        except UpstreamError as error:
            self._rec["upstream_error"] = error.message[:300]
            try:
                self._error(error.status, error.code, error.message)
            except ClientGone:
                self._rec["client_aborted"] = "while reporting an upstream error"
        except Exception as error:  # noqa: BLE001 (the gate must answer and log)
            self._rec["exception"] = f"{type(error).__name__}: {error}"[:300]
            self.close_connection = True
            try:
                self._error(500, "UNKNOWN", "internal gate error")
            except Exception:  # noqa: BLE001
                pass
        finally:
            self._rec["ms"] = round((time.monotonic() - start) * 1000, 1)
            self.gate.log.write(self._rec)

    def _route(self) -> None:
        cfg = self.gate.config
        rec = self._rec
        if cfg.enforce_host and cfg.public_host:
            host = (self.headers.get("Host") or "").rsplit(":", 1)[0].lower()
            if host != cfg.public_host.lower():
                rec["kind"] = "host"
                self._error(404, "NAME_UNKNOWN", "unknown host")
                return
        path = self.path.split("?", 1)[0]
        query = self.path.split("?", 1)[1] if "?" in self.path else ""
        if path in ("/v2", "/v2/"):
            rec["kind"] = "ping"
            if self.command not in ("GET", "HEAD"):
                self._error(405, "UNSUPPORTED", "the image gate is pull only")
                return
            body = b"{}"
            self._headers(200, [("Content-Type", "application/json"), ("Content-Length", str(len(body)))])
            if self.command == "GET":
                self._write(body)
            rec["status"] = 200
            return
        if path == "/_gate/health":
            rec["kind"] = "health"
            body = json.dumps(
                {"ok": True, "mode": cfg.mode, "exceptions": cfg.exceptions,
                 "denylist_sha256": self.gate.denylist.sha256,
                 "images": len(self.gate.denylist.raw.get("images") or {}),
                 "upstream": dict(self.gate.upstream.stats)}
            ).encode()
            self._headers(200, [("Content-Type", "application/json"), ("Content-Length", str(len(body)))])
            if self.command == "GET":
                self._write(body)
            rec["status"] = 200
            return
        if self.command not in ("GET", "HEAD") or UPLOAD_RE.match(path):
            rec["kind"] = "write"
            self._error(405, "UNSUPPORTED", "the image gate is pull only")
            return
        match = PATH_RE.match(path)
        tags = TAGS_RE.match(path) if match is None else None
        if match is None and tags is None:
            rec["kind"] = "other"
            self._error(404, "NAME_UNKNOWN", "not a pull endpoint of this registry")
            return
        path_name = (match or tags).group("name")  # type: ignore[union-attr]
        if cfg.path_key:
            key, slash, rest = path_name.partition("/")
            if key != cfg.path_key or not slash:
                rec["kind"] = "path-key"
                rec["decision"] = "refused"
                rec["rule"] = "path-key"
                self._error(404, "NAME_UNKNOWN", "repository name not known to registry")
                return
            path_name = rest
        rec["name"] = path_name
        try:
            name = split_name(path_name)
        except RefError as error:
            rec["kind"] = "name"
            rec["decision"] = "refused"
            rec["rule"] = "name-invalid"
            self._error(400, "NAME_INVALID", str(error))
            return
        rec["registry"] = name.registry
        rec["repository"] = name.canonical
        if tags is not None:
            rec["kind"] = "tags"
            self._tags(name, query, path_name)
        elif match.group("kind") == "manifests":  # type: ignore[union-attr]
            rec["kind"] = "manifest"
            self._manifest(name, match.group("ref"))  # type: ignore[union-attr]
        else:
            rec["kind"] = "blob"
            self._blob(name, match.group("ref"))  # type: ignore[union-attr]

    # -- endpoints -----------------------------------------------------------------------

    def _manifest(self, name: Name, reference: str) -> None:
        rec = self._rec
        rec["reference"] = reference
        if not (is_digest(reference) or TAG_RE.match(reference)):
            self._error(400, "MANIFEST_INVALID", "invalid tag or digest")
            return
        policy = self.gate.policy
        decision = policy.check_name(name, reference, "manifest")
        rec.update(decision.as_log())
        if not decision.allowed:
            self._refuse(decision)
            return
        accept = ", ".join(self.headers.get_all("Accept") or []) or MANIFEST_TYPES
        body, media_type, digest = self.gate.resolve_manifest(name, reference, accept, rec)
        rec["digest"] = digest
        rec["media_type"] = media_type
        content = policy.check_manifest(name, digest, body, decision.exception)
        child = policy.amd64_child(body) if content.allowed else None
        if child is not None:
            # Index resolution: the linux/amd64 image the client will build
            # must pass the content rules too (it is cached for the client's
            # next request, so this costs no extra upstream request).
            rec["child"] = child
            child_rec: dict[str, Any] = {}
            child_body, _child_type, _ = self.gate.resolve_manifest(name, child, accept, child_rec)
            rec["child_cache"] = child_rec.get("cache")
            exception = decision.exception and policy.exception_for(name, child) is not None
            found = policy.check_manifest(name, child, child_body, exception)
            if not found.allowed:
                content = Decision(False, found.rule, f"its linux/amd64 image: {found.reason}", found.task)
        if not content.allowed:
            rec.update(content.as_log())
            self._refuse(content)
            return
        self._headers(
            200,
            [
                ("Content-Type", media_type),
                ("Content-Length", str(len(body))),
                ("Docker-Content-Digest", digest),
                ("ETag", f'"{digest}"'),
            ],
        )
        if self.command == "GET":
            self._write(body)
            rec["bytes"] = len(body)
        rec["status"] = 200

    def _blob(self, name: Name, digest: str) -> None:
        rec = self._rec
        rec["reference"] = digest
        if not is_digest(digest):
            self._error(400, "DIGEST_INVALID", "blob digests must be sha256")
            return
        decision = self.gate.policy.check_name(name, digest, "blob")
        rec.update(decision.as_log())
        if not decision.allowed:
            self._refuse(decision)
            return
        path = f"/v2/{name.remote}/blobs/{digest}"
        upstream = self.gate.upstream
        if self.command == "HEAD":
            with upstream.open(name.registry, "HEAD", path, {}, repository=name.remote) as resp:
                rec["upstream_status"] = resp.status
                rec["upstream_auth"] = resp.auth
                if resp.status != 200:
                    raise _upstream_failure(resp.status, "blob", name.registry)
                headers = [
                    ("Content-Type", "application/octet-stream"),
                    ("Docker-Content-Digest", digest),
                    ("Accept-Ranges", "bytes"),
                ]
                if resp.length is not None:
                    headers.append(("Content-Length", str(resp.length)))
                self._headers(200, headers)
            rec["status"] = 200
            return
        range_header = self.headers.get("Range")
        wanted = RANGE_RE.match(range_header.strip()) if range_header else None
        if wanted and not (wanted.group(1) or wanted.group(2)):
            wanted = None
        rec["range"] = range_header if range_header else None
        resp = upstream.open(
            name.registry, "GET", path, {"Range": range_header} if wanted else {}, repository=name.remote
        )
        with resp:
            rec["upstream_status"] = resp.status
            rec["upstream_auth"] = resp.auth
            rec["upstream_host"] = resp.url.split("/")[2] if "://" in resp.url else None
            if resp.status == 206 and wanted:
                self._stream_partial(resp, resp.header("content-range") or "", resp.length)
            elif resp.status == 416 and wanted:
                self._error(416, "RANGE_INVALID", "requested range not satisfiable",
                            headers=[("Content-Range", resp.header("content-range") or "bytes */*")])
            elif resp.status == 200 and wanted and resp.length is not None:
                self._slice(resp, wanted, resp.length)
            elif resp.status == 200:
                self._stream_verified(resp, digest)
            else:
                raise _upstream_failure(resp.status, "blob", name.registry)

    def _slice(self, resp: Any, wanted: re.Match[str], total: int) -> None:
        """A range served from a full upstream body (the upstream ignored it)."""
        first, last = wanted.group(1), wanted.group(2)
        if first:
            start = int(first)
            end = min(int(last), total - 1) if last else total - 1
        else:
            length = int(last)
            start, end = max(0, total - length), total - 1
        if start >= total or end < start:
            self._error(416, "RANGE_INVALID", "requested range not satisfiable",
                        headers=[("Content-Range", f"bytes */{total}")])
            return
        skip = start
        while skip:
            chunk = resp.read(min(CHUNK, skip))
            if not chunk:
                raise UpstreamError(502, "UNAVAILABLE", "upstream body ended early")
            skip -= len(chunk)
        self._stream_partial(resp, f"bytes {start}-{end}/{total}", end - start + 1)

    def _stream_partial(self, resp: Any, content_range: str, length: int | None) -> None:
        headers = [("Content-Type", "application/octet-stream"), ("Content-Range", content_range),
                   ("Accept-Ranges", "bytes")]
        if length is None:
            headers.append(("Transfer-Encoding", "chunked"))
            self._chunked = True
        else:
            headers.append(("Content-Length", str(length)))
        self._headers(206, headers)
        self._rec["status"] = 206
        sent = 0
        remaining = length
        while remaining is None or remaining > 0:
            chunk = resp.read(CHUNK if remaining is None else min(CHUNK, remaining))
            if not chunk:
                break
            self._write(chunk)
            sent += len(chunk)
            if remaining is not None:
                remaining -= len(chunk)
        if self._chunked:
            self._finish_chunked()
        self._rec["bytes"] = sent
        if length is not None and sent != length:
            self._rec["truncated"] = True
            self._abort()

    def _stream_verified(self, resp: Any, digest: str) -> None:
        total = resp.length
        headers = [("Content-Type", "application/octet-stream"), ("Docker-Content-Digest", digest),
                   ("Accept-Ranges", "bytes")]
        if total is None:
            headers.append(("Transfer-Encoding", "chunked"))
            self._chunked = True
        else:
            headers.append(("Content-Length", str(total)))
        self._headers(200, headers)
        self._rec["status"] = 200
        hasher = hashlib.sha256()
        sent = 0
        pending = b""
        while True:
            chunk = resp.read(CHUNK)
            if not chunk:
                break
            hasher.update(chunk)
            if pending:
                self._write(pending)
                sent += len(pending)
            pending = chunk
        complete = total is None or sent + len(pending) == total
        verified = complete and "sha256:" + hasher.hexdigest() == digest
        self._rec["verified"] = verified
        if not verified:
            # Never complete a body that does not match its digest: stop short
            # of the announced length (or the chunked terminator) and close.
            self._rec["bytes"] = sent
            self._rec["digest_mismatch" if complete else "truncated"] = True
            self._abort()
            return
        self._write(pending)
        sent += len(pending)
        if self._chunked:
            self._finish_chunked()
        self._rec["bytes"] = sent

    def _finish_chunked(self) -> None:
        try:
            self.wfile.write(b"0\r\n\r\n")
        except (BrokenPipeError, ConnectionResetError, ssl.SSLError) as error:
            raise ClientGone(str(error)) from None

    def _tags(self, name: Name, query: str, path_name: str) -> None:
        rec = self._rec
        decision = self.gate.policy.check_name(name, None, "tags")
        rec.update(decision.as_log())
        if not decision.allowed:
            self._refuse(decision)
            return
        path = f"/v2/{name.remote}/tags/list" + (f"?{query}" if query else "")
        with self.gate.upstream.open(name.registry, "GET", path, {}, repository=name.remote) as resp:
            rec["upstream_status"] = resp.status
            rec["upstream_auth"] = resp.auth
            if resp.status != 200:
                raise _upstream_failure(resp.status, "tags", name.registry)
            body = resp.read_all(8 << 20)
            link = resp.header("link")
        headers = [("Content-Type", "application/json"), ("Content-Length", str(len(body)))]
        if link:
            prefix = f"/v2/{self.gate.config.path_key}/" if self.gate.config.path_key else "/v2/"
            rewritten = re.sub(r"</v2/[^?>]+/tags/list", f"<{prefix}{path_name}/tags/list", link)
            headers.append(("Link", rewritten))
        self._headers(200, headers)
        if self.command == "GET":
            self._write(body)
        rec["status"] = 200


class GateServer(ThreadingHTTPServer):
    daemon_threads = True
    gate: Gate

    def handle_error(self, request: Any, client_address: Any) -> None:
        """Connection level failures (TLS handshakes, resets) are one log
        line each, never a traceback on stderr."""
        import sys

        error = sys.exc_info()[1]
        self.gate.log.write(
            {"t": round(time.time(), 3), "kind": "connection", "client": str(client_address[0]),
             "error": f"{type(error).__name__}: {error}"[:300]}
        )


def make_server(gate: Gate) -> ThreadingHTTPServer:
    """A threading HTTP(S) server bound to the configured address."""
    handler = type("GateHandler", (Handler,), {"gate": gate})
    server_class = GateServer
    if ":" in gate.config.listen_host:
        server_class = type("GateServer6", (GateServer,), {"address_family": socket.AF_INET6})
    server = server_class((gate.config.listen_host, gate.config.listen_port), handler)
    server.gate = gate
    server.daemon_threads = True
    if gate.config.tls_cert:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_cert_chain(gate.config.tls_cert, gate.config.tls_key)
        # The handshake runs in the handler thread, not in the accept loop.
        server.socket = context.wrap_socket(server.socket, server_side=True, do_handshake_on_connect=False)
    return server
