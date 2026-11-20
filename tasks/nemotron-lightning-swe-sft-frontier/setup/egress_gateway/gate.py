"""Operator only routes of the online verify gate (DESIGN_v3 5.6, 7.4; review R11).

Both exist only while the configuration's gate is open (gate.enabled, and
gate.until not passed); otherwise /pypi-asof answers 404 and the proxy 403.
Neither is ever reachable with a Work token.

/pypi-asof/<token>[/t/<label>]/simple/<project>/ is PyPI's simple index as
of the cutoff T: only files uploaded at or before T (and with a sha256)
are listed, as PEP 503 HTML in the format of setup/build_mirror_lock.py's
asof index (the lock's own builder), with links to
/pypi-asof/<token>[/t/<label>]/files/<filename>. Every page and file is
logged per token name and label (the instance id the verify sandbox puts in
its index URL), with the file's sha256 and size.

The CONNECT proxy (and absolute form http:// requests) authenticates with
Proxy-Authorization Basic <label>:<operator token>, refuses non public
target addresses unless gate.allow_private lists the host, and logs per
tunnel the token name, label, host, port, bytes in each direction and
seconds: the census of non index hosts a verifier reached.

Both logs also carry the field names of build_mirror_lock.py's own index
and census logs (tag for the label, kind, method, target), and the index
cache under <state>/cache/pypi-asof has its cache layout, so the lock's
assemble and summary steps read the gate's records and cache directly
(--asof-log <state>/logs/pypi-asof.jsonl --asof-cache <state>/cache/pypi-asof).
"""
from __future__ import annotations

import asyncio
import base64
import datetime as _dt
import hashlib
import html
import json
import os
import re
import time
from urllib.parse import quote, unquote, urljoin, urlsplit

from .state import atomic_write
from .wire import Headers, HttpError, ResponseWriter, pipe, resolve_target, send_simple

LABEL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@+-]{0,127}$")


def parse_time(text):
    """Seconds since the epoch of an ISO 8601 time; no zone means UTC (as build_mirror_lock.parse_time)."""
    value = text.strip().replace("Z", "+00:00")
    if "." in value:
        head, _, tail = value.partition(".")
        frac = re.match(r"\d+", tail).group(0)
        value = head + "." + frac[:6].ljust(6, "0") + tail[len(frac):]
    moment = _dt.datetime.fromisoformat(value)
    return (moment if moment.tzinfo else moment.replace(tzinfo=_dt.timezone.utc)).timestamp()


def normalize(name):
    return re.sub(r"[-_.]+", "-", name).lower()


def version_of(filename):
    """The version part of a wheel or sdist file name (as build_mirror_lock.version_of)."""
    if filename.endswith(".whl"):
        parts = filename[:-4].split("-")
        return parts[1] if len(parts) >= 5 else None
    for ext in (".tar.gz", ".tar.bz2", ".tgz", ".zip", ".tar.xz", ".tar"):
        if filename.endswith(ext):
            return filename[: -len(ext)].rsplit("-", 1)[-1]
    return None


async def relay(client_reader, client_writer, up_reader, up_writer, idle, grace=5.0):
    """Tunnel both ways; ends when the target closes (plus a short grace for the client) or on idle."""
    up, down = [0], [0]
    up_task = asyncio.create_task(pipe(client_reader, up_writer, up, idle))
    down_task = asyncio.create_task(pipe(up_reader, client_writer, down, idle))
    done, _ = await asyncio.wait({up_task, down_task}, return_when=asyncio.FIRST_COMPLETED)
    if down_task in done:
        try:
            await asyncio.wait_for(asyncio.shield(up_task), grace)
        except asyncio.TimeoutError:
            up_task.cancel()
    else:
        await down_task
    await asyncio.gather(up_task, down_task, return_exceptions=True)
    up_writer.close()
    return up[0], down[0]


class AsofIndex:
    def __init__(self, gw):
        self.gw = gw
        self.cfg = gw.config
        self.root = gw.state.root / "cache" / "pypi-asof"
        (self.root / "json").mkdir(parents=True, exist_ok=True)
        (self.root / "files").mkdir(parents=True, exist_ok=True)
        self.files = {}
        meta = self.root / "files.jsonl"
        if meta.exists():
            for line in meta.read_text().splitlines():
                if line.strip():
                    item = json.loads(line)
                    self.files[item["filename"]] = item
        self.locks = {}

    @property
    def cutoff(self):
        return parse_time(self.cfg.asof_cutoff)

    async def _get(self, url, accept=None):
        headers = Headers([("User-Agent", "d153-egress-gateway/1"), ("Accept-Encoding", "identity")])
        if accept:
            headers.set("Accept", accept)
        for attempt in range(4):
            try:
                resp = await self.gw.upstream.request("GET", url, headers, None, timeout=120)
                try:
                    if resp.status == 404:
                        return None
                    if resp.status in (301, 302, 307, 308) and resp.headers.get("location"):
                        url = urljoin(url, resp.headers["location"])
                        continue
                    if resp.status != 200:
                        raise ConnectionError(f"upstream status {resp.status}")
                    return await resp.read(512 * 1024 * 1024)
                finally:
                    resp.close()
            except (OSError, ConnectionError, asyncio.TimeoutError):
                if attempt == 3:
                    raise
                await asyncio.sleep(1 + 2 * attempt)
        return None

    async def project(self, name):
        norm = normalize(name)
        path = self.root / "json" / f"{norm}.json"
        lock = self.locks.setdefault("p:" + norm, asyncio.Lock())
        async with lock:
            if path.exists():
                data = json.loads(path.read_text())
            else:
                raw = await self._get(f"{self.cfg.asof_upstream}/{norm}/", "application/vnd.pypi.simple.v1+json")
                if raw is None:
                    return None
                data = json.loads(raw)
                data["_fetched"] = _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                atomic_write(path, json.dumps(data).encode())
        cutoff = self.cutoff
        kept = []
        for item in data.get("files", []):
            uploaded = item.get("upload-time")
            if uploaded and parse_time(uploaded) > cutoff:
                continue
            sha = (item.get("hashes") or {}).get("sha256")
            filename = item.get("filename")
            if not sha or not isinstance(filename, str) or "/" in filename or "\\" in filename or filename in ("", ".", ".."):
                continue
            kept.append({"filename": item["filename"], "project": data.get("name") or norm, "version": version_of(filename),
                         "url": item["url"], "sha256": sha, "size": item.get("size"),
                         "requires_python": item.get("requires-python") or None,
                         "yanked": item.get("yanked") or False, "upload_time": uploaded})
        for entry in kept:
            self.files.setdefault(entry["filename"], entry)
        return {"name": data.get("name") or norm, "files": kept}

    def page(self, name, project):
        lines = ["<!DOCTYPE html>", "<html>",
                 f'<head><meta name="pypi:repository-version" content="1.0"><title>Links for {html.escape(normalize(name))}</title></head>',
                 "<body>", f"<h1>Links for {html.escape(normalize(name))}</h1>"]
        for item in project["files"]:
            attrs = f'href="../../files/{quote(item["filename"])}#sha256={item["sha256"]}"'
            if item["requires_python"]:
                attrs += f' data-requires-python="{html.escape(item["requires_python"], quote=True)}"'
            if item["yanked"]:
                reason = item["yanked"] if isinstance(item["yanked"], str) else ""
                attrs += f' data-yanked="{html.escape(reason, quote=True)}"'
            lines.append(f"<a {attrs}>{html.escape(item['filename'])}</a><br/>")
        lines += ["</body>", "</html>", ""]
        return "\n".join(lines).encode()

    async def file(self, filename):
        entry = self.files.get(filename)
        if entry is None:
            return None, None
        target = self.root / "files" / entry["sha256"][:2] / filename
        lock = self.locks.setdefault("f:" + filename, asyncio.Lock())
        async with lock:
            if target.exists() and (entry.get("size") is None or target.stat().st_size == entry["size"]):
                return target, entry
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp = target.with_name(target.name + f".{os.getpid()}.part")
            resp = await self.gw.upstream.request("GET", entry["url"], Headers([("User-Agent", "d153-egress-gateway/1"),
                                                                              ("Accept-Encoding", "identity")]), None, timeout=300)
            digest = hashlib.sha256()
            try:
                if resp.status != 200:
                    raise ConnectionError(f"upstream status {resp.status}")
                with open(tmp, "wb") as out:
                    async for chunk in resp.chunks(1 << 20):
                        digest.update(chunk)
                        out.write(chunk)
            finally:
                resp.close()
            if digest.hexdigest() != entry["sha256"]:
                tmp.unlink(missing_ok=True)
                raise ConnectionError(f"{filename}: sha256 differs from the index")
            os.replace(tmp, target)
            with open(self.root / "files.jsonl", "a") as meta:
                meta.write(json.dumps(entry, sort_keys=True) + "\n")
            return target, entry


class GateRoutes:
    def __init__(self, gw):
        self.gw = gw
        self.cfg = gw.config
        self.index = AsofIndex(gw)

    def _token(self, token):
        found = self.cfg.authenticate(token)
        if found is None or found[1] != "operator":
            return None
        return found[0]

    async def pypi(self, req, ctx, rest):
        """rest is the path after /pypi-asof/."""
        if not self.cfg.gate_open():
            self.gw.state.log("pypi-asof", event="refused_closed")
            raise HttpError(404, "not found", content_type="text/plain")
        parts = [unquote(p) for p in rest.split("?", 1)[0].split("/")]
        token, parts = parts[0], parts[1:]
        name = self._token(token)
        if name is None:
            self.gw.state.log("pypi-asof", event="refused_token")
            raise HttpError(404, "not found", content_type="text/plain")
        ctx.token_name = name
        label = "-"
        if len(parts) >= 2 and parts[0] == "t":
            label, parts = parts[1], parts[2:]
            if not LABEL.match(label):
                raise HttpError(400, "bad label", content_type="text/plain")
        ctx.label = label
        trailing = [p for p in parts if p != ""]
        head = req.method == "HEAD"
        if req.method not in ("GET", "HEAD"):
            raise HttpError(405, "method not allowed", content_type="text/plain")
        records = self.gw.state.logs["pypi-asof"]

        def note(**record):
            # every record names the token and the label (also as tag, the lock builder's field)
            records.write(token=name, label=label, tag=label, **record)

        try:
            if trailing == ["simple"]:
                body = b"<!DOCTYPE html><html><body></body></html>\n"
                ctx.status = 200
                await send_simple(req.writer, 200, body, "text/html; charset=utf-8", head=head, version=req.version)
                note(kind="root", status=200)
            elif len(trailing) == 2 and trailing[0] == "simple":
                project = await self.index.project(trailing[1])
                if project is None:
                    ctx.status = 404
                    await send_simple(req.writer, 404, b"not found\n", "text/plain", head=head, version=req.version)
                    note(kind="page", project=normalize(trailing[1]), status=404, method=req.method)
                else:
                    body = self.index.page(trailing[1], project)
                    ctx.status = 200
                    await send_simple(req.writer, 200, body, "text/html; charset=utf-8", head=head, version=req.version)
                    note(kind="page", project=normalize(trailing[1]), status=200, method=req.method,
                         files=len(project["files"]))
            elif len(trailing) == 2 and trailing[0] == "files":
                path, entry = await self.index.file(trailing[1])
                if path is None:
                    ctx.status = 404
                    await send_simple(req.writer, 404, b"not found\n", "text/plain", head=head, version=req.version)
                    note(kind="file", filename=trailing[1], status=404, method=req.method)
                else:
                    size = path.stat().st_size
                    writer = ResponseWriter(req.writer, version=req.version, head=head)
                    await writer.start(200, Headers([("Content-Type", "application/octet-stream")]), length=size)
                    ctx.status = 200
                    if not head:
                        with open(path, "rb") as stream:
                            while True:
                                data = await asyncio.to_thread(stream.read, 1 << 20)
                                if not data:
                                    break
                                await writer.write(data)
                    await writer.finish()
                    note(kind="file", filename=trailing[1], project=entry["project"], status=200,
                         method=req.method, sha256=entry["sha256"], bytes=size)
            else:
                ctx.status = 404
                await send_simple(req.writer, 404, b"not found\n", "text/plain", head=head, version=req.version)
                note(kind="other", status=404, method=req.method)
        except (ConnectionError, OSError, asyncio.TimeoutError, ValueError) as exc:
            note(kind="error", error=f"{type(exc).__name__}: {exc}")
            raise HttpError(502, "upstream error", content_type="text/plain") from None
        return req.keep_alive

    def _proxy_auth(self, req):
        value = req.headers.get("proxy-authorization") or ""
        scheme, _, data = value.partition(" ")
        if scheme.lower() != "basic":
            return None, None
        try:
            user, _, password = base64.b64decode(data.strip()).decode("utf-8").partition(":")
        except (ValueError, UnicodeDecodeError):
            return None, None
        name = self._token(password)
        label = user if user and LABEL.match(user) else "-"
        return name, label

    async def _open(self, host, port):
        """A stream to a census target: public addresses only (gate.allow_private excepted), through the
        gateway's upstream proxy when one is configured, else to the resolved address directly."""
        addresses = await resolve_target(host, port, self.cfg.gate_allow_private)
        if self.gw.upstream.proxy is not None:
            return await self.gw.upstream.tunnel(host, port)
        for address in addresses:
            try:
                return await asyncio.wait_for(asyncio.open_connection(address, port), 30)
            except (OSError, asyncio.TimeoutError):
                continue
        raise HttpError(502, "connect failed")

    def _census(self, event, name, label, host, port, **fields):
        """One census record: kind, tag and target are the lock builder's census field names."""
        authority = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
        self.gw.state.logs["connect"].write(event=event, kind=event, token=name, label=label, tag=label, host=host,
                                            port=port, target=authority, **fields)

    async def _refuse(self, req, status, message, *, authenticate=False):
        headers = [("Proxy-Authenticate", 'Basic realm="d153-gate"')] if authenticate else []
        await send_simple(req.writer, status, message.encode() + b"\n", "text/plain", headers, version=req.version, close=True)

    async def connect(self, req, ctx):
        log = self.gw.state.logs["connect"]
        target = req.target
        if not self.cfg.gate_open():
            ctx.status = 403
            log.write(event="refused_closed", target=target)
            await self._refuse(req, 403, "the gate proxy is closed")
            return False
        name, label = self._proxy_auth(req)
        if name is None:
            ctx.status = 407
            log.write(event="refused_auth", target=target)
            await self._refuse(req, 407, "proxy authentication required", authenticate=True)
            return False
        ctx.token_name, ctx.label = name, label
        host, sep, port = target.rpartition(":")
        host = host.strip("[]")
        if not sep or not host or not port.isdigit() or not 0 < int(port) < 65536:
            ctx.status = 400
            await self._refuse(req, 400, "CONNECT needs host:port")
            return False
        started = time.time()
        try:
            up_reader, up_writer = await self._open(host, int(port))
        except HttpError as exc:
            ctx.status = exc.status
            self._census("tunnel", name, label, host, int(port), status=exc.status, error=exc.message)
            await self._refuse(req, exc.status, exc.message)
            return False
        except OSError as exc:
            ctx.status = 502
            self._census("tunnel", name, label, host, int(port), status=502, error=str(exc))
            await self._refuse(req, 502, "resolve failed")
            return False
        req.writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        await req.writer.drain()
        ctx.status = 200
        up, down = await relay(req.reader, req.writer, up_reader, up_writer, self.cfg.gate_idle)
        self._census("tunnel", name, label, host, int(port), status=200, sent=up, received=down,
                     seconds=round(time.time() - started, 3))
        ctx.extra = {"sent": up, "received": down}
        return False

    async def forward(self, req, ctx):
        """Absolute form http:// request through the gate proxy (plain HTTP census)."""
        log = self.gw.state.logs["connect"]
        if not self.cfg.gate_open():
            ctx.status = 403
            log.write(event="refused_closed", target=req.target)
            await self._refuse(req, 403, "the gate proxy is closed")
            return False
        name, label = self._proxy_auth(req)
        if name is None:
            ctx.status = 407
            log.write(event="refused_auth", target=req.target)
            await self._refuse(req, 407, "proxy authentication required", authenticate=True)
            return False
        ctx.token_name, ctx.label = name, label
        parts = urlsplit(req.target)
        if parts.scheme != "http" or not parts.hostname:
            ctx.status = 400
            await self._refuse(req, 400, "only http:// targets are forwarded; use CONNECT for https")
            return False
        port = parts.port or 80
        started = time.time()
        try:
            up_reader, up_writer = await self._open(parts.hostname, port)
        except (HttpError, OSError, asyncio.TimeoutError) as exc:
            status = exc.status if isinstance(exc, HttpError) else 502
            ctx.status = status
            self._census("forward", name, label, parts.hostname, port, status=status)
            await self._refuse(req, status, "forward failed")
            return False
        headers = Headers((k, v) for k, v in req.headers.items
                          if k.lower() not in ("proxy-authorization", "proxy-connection", "connection", "keep-alive"))
        headers.set("Connection", "close")
        target = (parts.path or "/") + ("?" + parts.query if parts.query else "")
        up_writer.write(f"{req.method} {target} HTTP/1.1\r\n".encode("latin-1") + headers.encode() + b"\r\n")
        sent = 0
        async for chunk in req.body.chunks():
            if req.body.mode == "chunked":
                up_writer.write(b"%x\r\n" % len(chunk) + chunk + b"\r\n")
            else:
                up_writer.write(chunk)
            sent += len(chunk)
        if req.body.mode == "chunked":
            up_writer.write(b"0\r\n\r\n")
        await up_writer.drain()
        down = [0]
        await pipe(up_reader, req.writer, down, self.cfg.gate_idle)
        up_writer.close()
        ctx.status = 200
        self._census("forward", name, label, parts.hostname, port, status=200, sent=sent, received=down[0],
                     seconds=round(time.time() - started, 3))
        return False
