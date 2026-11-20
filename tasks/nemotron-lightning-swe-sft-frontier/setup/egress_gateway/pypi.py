"""/pypi: the current PyPI index for Work's own tooling (decision 15 e), minus the benchmark package deny list.

Work points pip or uv at the route with the Work token in the URL (the
client sends it as HTTP basic authentication; egress.py env prints the
lines):

    PIP_INDEX_URL=https://d153:<token>@<gateway>/pypi/simple
    UV_DEFAULT_INDEX=https://d153:<token>@<gateway>/pypi/simple

Served endpoints:

    GET /pypi/simple/                      an empty root page (clients ask per project)
    GET /pypi/simple/<project>/            the project page: PEP 503 HTML, or PEP 691 JSON when the
                                           client asks for application/vnd.pypi.simple.v1+json
    GET /pypi/files/<filename>             the file, streamed from the upstream file host
    GET /pypi/files/<filename>.metadata    the core metadata of a wheel (PEP 658) when the index has it

Every listed file carries its sha256 (files without one are left out), the
gateway checks each streamed file against it and logs page and file
requests per token name. A project whose normalized name matches a glob of
data-policy.json egress.pypi.deny (benchmark harness and data packages) is
refused, together with its files. Upstream redirects are followed to the
configured file hosts only. Nothing here is training data: a package never
becomes a row source.
"""
from __future__ import annotations

import asyncio
import hashlib
import html
import json
import re
import time
from urllib.parse import quote, unquote, urljoin, urlsplit

from .policy import normalize_project
from .wire import Headers, HttpError, ResponseWriter, send_simple

JSON_TYPE = "application/vnd.pypi.simple.v1+json"
REDIRECTS = (301, 302, 303, 307, 308)
FILENAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+!-]*$")


def project_of(filename):
    """The normalized project name of a wheel or sdist file name."""
    if filename.endswith(".whl"):
        return normalize_project(filename.split("-", 1)[0])
    for ext in (".tar.gz", ".tar.bz2", ".tgz", ".zip", ".tar.xz", ".tar"):
        if filename.endswith(ext):
            return normalize_project(filename[: -len(ext)].rsplit("-", 1)[0])
    return normalize_project(filename.split("-", 1)[0])


class PypiRoute:
    def __init__(self, gw):
        self.gw = gw
        self.cfg = gw.config
        self.policy = gw.policy
        self.pages = {}
        self.files = {}
        self.locks = {}
        self.upstream_host = (urlsplit(self.cfg.pypi_upstream).hostname or "").lower()

    def _log(self, ctx, **record):
        self.gw.state.log("pypi", token=ctx.token_name, **record)

    def _host_allowed(self, url):
        host = (urlsplit(url).hostname or "").lower()
        return urlsplit(url).scheme in ("http", "https") and (host == self.upstream_host or host in self.cfg.pypi_file_hosts)

    async def _open(self, url, accept=None):
        """GET with redirects followed to the index and file hosts only."""
        for _ in range(6):
            if not self._host_allowed(url):
                raise HttpError(502, "the index pointed outside pypi.file_hosts", content_type="text/plain")
            headers = Headers([("User-Agent", "d153-egress-gateway/1"), ("Accept-Encoding", "identity")])
            if accept:
                headers.set("Accept", accept)
            resp = await self.gw.upstream.request("GET", url, headers, None, timeout=120)
            location = resp.headers.get("location")
            if resp.status in REDIRECTS and location:
                resp.close()
                url = urljoin(url, location)
                continue
            return resp
        raise HttpError(502, "too many redirects from the index", content_type="text/plain")

    async def project(self, name):
        """The upstream PEP 691 page of a project (cached for pypi.page_ttl_sec), or None."""
        norm = normalize_project(name)
        cached = self.pages.get(norm)
        if cached and time.monotonic() - cached[0] < self.cfg.pypi_page_ttl:
            return cached[1]
        lock = self.locks.setdefault(norm, asyncio.Lock())
        async with lock:
            cached = self.pages.get(norm)
            if cached and time.monotonic() - cached[0] < self.cfg.pypi_page_ttl:
                return cached[1]
            resp = await self._open(f"{self.cfg.pypi_upstream}/{norm}/", JSON_TYPE)
            try:
                if resp.status == 404:
                    return None
                if resp.status != 200:
                    raise HttpError(502, f"the index answered {resp.status}", content_type="text/plain")
                data = json.loads(await resp.read(256 * 1024 * 1024))
            finally:
                resp.close()
            files = []
            for item in data.get("files", []):
                filename = item.get("filename")
                sha = (item.get("hashes") or {}).get("sha256")
                if not isinstance(filename, str) or not FILENAME.match(filename) or not isinstance(sha, str) \
                        or not re.fullmatch(r"[0-9a-f]{64}", sha) or not isinstance(item.get("url"), str):
                    continue
                meta = item.get("core-metadata", item.get("data-dist-info-metadata"))
                meta_sha = meta.get("sha256") if isinstance(meta, dict) else None
                entry = {"filename": filename, "url": urljoin(f"{self.cfg.pypi_upstream}/{norm}/", item["url"]), "sha256": sha,
                         "size": item.get("size"), "requires_python": item.get("requires-python") or None,
                         "yanked": item.get("yanked") or False, "upload_time": item.get("upload-time"),
                         "metadata_sha256": meta_sha if isinstance(meta_sha, str) else None,
                         "has_metadata": bool(meta)}
                files.append(entry)
                self.files[filename] = entry
            page = {"name": norm, "files": files, "versions": data.get("versions") or []}
            self.pages[norm] = (time.monotonic(), page)
            return page

    @staticmethod
    def html_page(page):
        lines = ["<!DOCTYPE html>", "<html>",
                 f'<head><meta name="pypi:repository-version" content="1.0"><title>Links for {html.escape(page["name"])}</title></head>',
                 "<body>", f"<h1>Links for {html.escape(page['name'])}</h1>"]
        for item in page["files"]:
            attrs = f'href="../../files/{quote(item["filename"])}#sha256={item["sha256"]}"'
            if item["requires_python"]:
                attrs += f' data-requires-python="{html.escape(item["requires_python"], quote=True)}"'
            if item["yanked"]:
                reason = item["yanked"] if isinstance(item["yanked"], str) else ""
                attrs += f' data-yanked="{html.escape(reason, quote=True)}"'
            if item["has_metadata"]:
                value = f"sha256={item['metadata_sha256']}" if item["metadata_sha256"] else "true"
                attrs += f' data-core-metadata="{value}" data-dist-info-metadata="{value}"'
            lines.append(f"<a {attrs}>{html.escape(item['filename'])}</a><br/>")
        lines += ["</body>", "</html>", ""]
        return "\n".join(lines).encode()

    @staticmethod
    def json_page(page):
        files = []
        for item in page["files"]:
            meta = ({"sha256": item["metadata_sha256"]} if item["metadata_sha256"] else True) if item["has_metadata"] else False
            files.append({"filename": item["filename"], "url": "../../files/" + quote(item["filename"]),
                          "hashes": {"sha256": item["sha256"]}, "requires-python": item["requires_python"],
                          "yanked": item["yanked"], "size": item["size"], "upload-time": item["upload_time"],
                          "core-metadata": meta, "data-dist-info-metadata": meta})
        return json.dumps({"meta": {"api-version": "1.1"}, "name": page["name"], "versions": page["versions"],
                           "files": files}).encode()

    async def handle(self, req, ctx, rest):
        if not self.cfg.pypi_enabled:
            raise HttpError(404, "the pypi route is not enabled", content_type="text/plain")
        if req.method not in ("GET", "HEAD"):
            raise HttpError(405, "the index is read only", content_type="text/plain")
        parts = [unquote(p) for p in rest.split("?", 1)[0].split("/") if p != ""]
        head = req.method == "HEAD"
        if parts == ["simple"]:
            ctx.status = 200
            await send_simple(req.writer, 200, b"<!DOCTYPE html><html><body></body></html>\n", "text/html; charset=utf-8",
                              head=head, version=req.version)
            return req.keep_alive
        if len(parts) == 2 and parts[0] == "simple":
            return await self.page(req, ctx, parts[1], head)
        if len(parts) == 2 and parts[0] == "files" and FILENAME.match(parts[1]):
            return await self.file(req, ctx, parts[1], head)
        raise HttpError(404, "not found", content_type="text/plain")

    async def page(self, req, ctx, name, head):
        norm = normalize_project(name)
        if self.policy.pypi_denied(norm):
            self._log(ctx, kind="page", project=norm, status=403, refused="deny")
            raise HttpError(403, f"{norm} is a benchmark package on the data policy's egress.pypi.deny list", content_type="text/plain")
        try:
            page = await self.project(norm)
        except (OSError, ConnectionError, asyncio.TimeoutError, ValueError) as exc:
            self._log(ctx, kind="page", project=norm, status=502, error=type(exc).__name__)
            raise HttpError(502, "the index could not be reached", content_type="text/plain") from None
        if page is None:
            ctx.status = 404
            self._log(ctx, kind="page", project=norm, status=404)
            await send_simple(req.writer, 404, b"not found\n", "text/plain", head=head, version=req.version)
            return req.keep_alive
        wants_json = JSON_TYPE in (req.headers.get("accept") or "")
        body = self.json_page(page) if wants_json else self.html_page(page)
        ctx.status = 200
        self._log(ctx, kind="page", project=norm, status=200, files=len(page["files"]), format="json" if wants_json else "html")
        await send_simple(req.writer, 200, body, JSON_TYPE if wants_json else "text/html; charset=utf-8", head=head,
                          version=req.version)
        return req.keep_alive

    async def file(self, req, ctx, filename, head):
        metadata = filename.endswith(".metadata")
        base = filename[: -len(".metadata")] if metadata else filename
        project = project_of(base)
        if self.policy.pypi_denied(project):
            self._log(ctx, kind="file", filename=filename, project=project, status=403, refused="deny")
            raise HttpError(403, f"{project} is a benchmark package on the data policy's egress.pypi.deny list", content_type="text/plain")
        entry = self.files.get(base)
        if entry is None:
            try:
                await self.project(project)
            except (OSError, ConnectionError, asyncio.TimeoutError, ValueError):
                raise HttpError(502, "the index could not be reached", content_type="text/plain") from None
            entry = self.files.get(base)
        if entry is None or (metadata and not entry["has_metadata"]):
            ctx.status = 404
            self._log(ctx, kind="file", filename=filename, project=project, status=404)
            await send_simple(req.writer, 404, b"not found\n", "text/plain", head=head, version=req.version)
            return req.keep_alive
        expected = entry["metadata_sha256"] if metadata else entry["sha256"]
        try:
            resp = await self._open(entry["url"] + (".metadata" if metadata else ""))
        except (OSError, ConnectionError, asyncio.TimeoutError):
            raise HttpError(502, "the file host could not be reached", content_type="text/plain") from None
        try:
            if resp.status != 200:
                ctx.status = 502
                self._log(ctx, kind="file", filename=filename, project=project, status=502, upstream=resp.status)
                raise HttpError(502, f"the file host answered {resp.status}", content_type="text/plain")
            length = resp.headers.get("content-length")
            size = int(length) if length and length.isdigit() else None
            if size is not None and size > self.cfg.pypi_max_file:
                raise HttpError(403, "the file is larger than pypi.max_file_gb", content_type="text/plain")
            writer = ResponseWriter(req.writer, version=req.version, head=head)
            ctx.response = writer
            await writer.start(200, Headers([("Content-Type", "application/octet-stream")]), length=size)
            ctx.status = 200
            digest = hashlib.sha256()
            sent = 0
            if not head:
                async for chunk in resp.chunks(1 << 20):
                    digest.update(chunk)
                    sent += len(chunk)
                    if sent > self.cfg.pypi_max_file:
                        raise ConnectionError("file larger than pypi.max_file_gb")
                    await writer.write(chunk)
            await writer.finish()
        finally:
            resp.close()
        ok = head or expected is None or digest.hexdigest() == expected
        self._log(ctx, kind="metadata" if metadata else "file", filename=filename, project=project, status=200,
                  bytes=sent, sha256=None if head else digest.hexdigest(), checked=ok and not head and expected is not None)
        if not ok:
            # The client checks the sha256 of the index too; the mismatch is recorded and the connection closed.
            self.gw.state.log("events", event="pypi_sha256_mismatch", filename=filename)
            return False
        return req.keep_alive and not writer.close_after
