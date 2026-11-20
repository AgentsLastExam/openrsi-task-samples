"""/arxiv: read only access to arXiv for papers about datasets (decision 15 f).

    GET /arxiv/api/query?search_query=...   the export query API (Atom), on arxiv.api_base
    GET /arxiv/abs/<id>, /arxiv/pdf/<id>, /arxiv/html/<id>, /arxiv/list/<archive>/<period>,
        /arxiv/e-print/<id>, /arxiv/src/<id>                  pages, papers and sources, on arxiv.base

Only GET and HEAD; redirects are followed to the configured arXiv hosts
only (a paper page that points elsewhere, for example to a code host, is not
followed); bodies are streamed with a size cap and every request is logged
per token name. Nothing here is training data.
"""
from __future__ import annotations

from urllib.parse import quote, unquote, urljoin, urlsplit

from .wire import Headers, HttpError, ResponseWriter

REDIRECTS = (301, 302, 303, 307, 308)
PAGE_PREFIXES = frozenset({"abs", "pdf", "html", "list", "e-print", "src"})
PASS_HEADERS = ("content-type", "last-modified", "etag", "content-disposition")


class ArxivRoute:
    def __init__(self, gw):
        self.gw = gw
        self.cfg = gw.config

    def _allowed(self, url):
        parts = urlsplit(url)
        return parts.scheme in ("http", "https") and (parts.hostname or "").lower() in self.cfg.arxiv_hosts

    async def handle(self, req, ctx, rest):
        if not self.cfg.arxiv_enabled:
            raise HttpError(404, "the arxiv route is not enabled", content_type="text/plain")
        if req.method not in ("GET", "HEAD"):
            raise HttpError(405, "arXiv access is read only", content_type="text/plain")
        parts = [unquote(p) for p in rest.split("?", 1)[0].split("/") if p != ""]
        if parts[:2] == ["api", "query"] and len(parts) == 2:
            url = self.cfg.arxiv_api_base + "/api/query"
        elif parts and parts[0] in PAGE_PREFIXES and len(parts) >= 2 and all(".." != p for p in parts):
            url = self.cfg.arxiv_base + "/" + "/".join(quote(p, safe="") for p in parts)
        else:
            raise HttpError(404, "arXiv endpoints: api/query, abs, pdf, html, list, e-print, src", content_type="text/plain")
        if req.query:
            url += "?" + req.query
        status, sent = await self.forward(req, ctx, url)
        self.gw.state.log("arxiv", path="/".join(parts), status=status, bytes=sent, token=ctx.token_name)
        return req.keep_alive and status != 0

    async def forward(self, req, ctx, url):
        for _ in range(6):
            if not self._allowed(url):
                raise HttpError(502, "arXiv redirected outside arxiv.hosts", content_type="text/plain")
            headers = Headers([("User-Agent", "d153-egress-gateway/1"), ("Accept-Encoding", "identity")])
            resp = await self.gw.upstream.request("GET", url, headers, None, timeout=120)
            location = resp.headers.get("location")
            if resp.status in REDIRECTS and location:
                resp.close()
                url = urljoin(url, location)
                continue
            break
        else:
            raise HttpError(502, "too many redirects from arXiv", content_type="text/plain")
        try:
            length = resp.headers.get("content-length")
            size = int(length) if length and length.isdigit() else None
            if size is not None and size > self.cfg.arxiv_max:
                raise HttpError(413, "the answer is larger than arxiv.max_mb", content_type="text/plain")
            out = Headers((k, v) for k, v in resp.headers.items if k.lower() in PASS_HEADERS)
            writer = ResponseWriter(req.writer, version=req.version, head=req.method == "HEAD")
            ctx.response = writer
            await writer.start(resp.status, out, length=size)
            ctx.status = resp.status
            sent = 0
            if req.method != "HEAD":
                async for chunk in resp.chunks(1 << 20):
                    sent += len(chunk)
                    if sent > self.cfg.arxiv_max:
                        raise ConnectionError("answer larger than arxiv.max_mb")
                    await writer.write(chunk)
            await writer.finish()
            return resp.status, sent
        finally:
            resp.close()
