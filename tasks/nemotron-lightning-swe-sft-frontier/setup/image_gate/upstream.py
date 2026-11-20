"""Authenticated reads from upstream registries (standard library only).

* Token auth as the distribution spec describes it: a 401 with a Bearer
  challenge sends the gate to the challenge's realm for a pull token of the
  repository's scope. With credentials configured for the registry, the
  token request carries them (HTTP Basic), so the token is the account's and
  pulls do not spend the anonymous per address budget. Credentials go only to
  the registry's own host or to the token hosts listed for it, and only over
  HTTPS when the registry endpoint is HTTPS.
* Blob redirects (Docker Hub and GHCR answer blob GETs with a redirect to a
  CDN) are followed by the gate itself; the Authorization header is dropped
  whenever a redirect leaves the registry's origin.
* Responses stream: callers read the body in chunks and close it.
* Every response says how the gate authenticated (``Response.auth``):
  ``none`` (the upstream asked for nothing), ``account`` (a token fetched
  with the configured account, or HTTP Basic) or ``anonymous`` (a token
  fetched without credentials). The pull log records it, so the audit can
  prove that no pull spent an anonymous budget.
"""

from __future__ import annotations

import base64
import http.client
import json
import re
import ssl
import threading
import time
import urllib.parse
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

USER_AGENT = "d153-image-gate/1"
REDIRECTS = frozenset({301, 302, 303, 307, 308})


class UpstreamError(Exception):
    """An upstream failure mapped to a registry error for the client."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


@dataclass
class RegistryConfig:
    key: str
    endpoint: str
    username: str | None = None
    password: str | None = field(default=None, repr=False)
    require_auth: bool = False
    token_hosts: tuple[str, ...] = ()
    ca_file: str | None = None

    def __post_init__(self) -> None:
        parsed = urllib.parse.urlsplit(self.endpoint)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise ValueError(f"{self.key}: endpoint must be http(s)://host[:port]")
        if parsed.path not in ("", "/") or parsed.query:
            raise ValueError(f"{self.key}: endpoint must not carry a path")
        if self.require_auth and not (self.username and self.password):
            raise ValueError(f"{self.key}: require_auth needs a username and a password file")
        self.endpoint = f"{parsed.scheme}://{parsed.netloc}"

    @property
    def origin(self) -> tuple[str, str, int]:
        return _origin(self.endpoint)

    @property
    def has_credentials(self) -> bool:
        return bool(self.username and self.password)


def _origin(url: str) -> tuple[str, str, int]:
    parsed = urllib.parse.urlsplit(url)
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    return parsed.scheme, (parsed.hostname or "").lower(), port


def _challenge(header: str) -> tuple[str, dict[str, str]]:
    scheme, _, params = header.strip().partition(" ")
    return scheme.lower(), dict(re.findall(r'(\w+)="([^"]*)"', params))


class Response:
    """One upstream response; the body streams through ``read``."""

    def __init__(self, conn: http.client.HTTPConnection, resp: http.client.HTTPResponse, url: str) -> None:
        self._conn = conn
        self._resp = resp
        self._on_close: Any = None
        self._closed = False
        self.auth = "none"
        self.url = url
        self.status = resp.status
        self.headers = {k.lower(): v for k, v in resp.getheaders()}

    def header(self, name: str) -> str | None:
        return self.headers.get(name.lower())

    @property
    def length(self) -> int | None:
        value = self.header("content-length")
        return int(value) if value and value.isdigit() else None

    def read(self, amount: int = -1) -> bytes:
        return self._resp.read() if amount < 0 else self._resp.read(amount)

    def read_all(self, limit: int) -> bytes:
        data = self._resp.read(limit + 1)
        if len(data) > limit:
            raise UpstreamError(502, "SIZE_INVALID", f"upstream body exceeds {limit} bytes")
        return data

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            # Read a short error body to its end, so the connection closes
            # cleanly instead of with a reset.
            if self.status >= 300 and (self.length or 0) <= (64 << 10):
                try:
                    self._resp.read(64 << 10)
                except (OSError, http.client.HTTPException):
                    pass
            self._resp.close()
        finally:
            self._conn.close()
            if self._on_close is not None:
                self._on_close()

    def __enter__(self) -> Response:
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()


class UpstreamClient:
    def __init__(
        self,
        registries: Mapping[str, RegistryConfig],
        *,
        timeout: float = 60.0,
        proxy: str | None = None,
        max_redirects: int = 5,
        max_connections: int = 64,
    ) -> None:
        self.registries = dict(registries)
        self.timeout = timeout
        self.proxy = urllib.parse.urlsplit(proxy) if proxy else None
        self.max_redirects = max_redirects
        self._slots = threading.BoundedSemaphore(max_connections)
        # (registry key, scope) -> (token, monotonic expiry, fetched with the account)
        self._tokens: dict[tuple[str, str], tuple[str, float, bool]] = {}
        self._lock = threading.Lock()
        self.stats = {"requests": 0, "token_requests": 0, "authenticated_tokens": 0,
                      "anonymous_tokens": 0}

    # -- connections ---------------------------------------------------------------

    def _ssl_context(self, registry: RegistryConfig) -> ssl.SSLContext:
        context = ssl.create_default_context(cafile=registry.ca_file)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        return context

    def _connect(self, url: str, registry: RegistryConfig) -> tuple[http.client.HTTPConnection, str]:
        parsed = urllib.parse.urlsplit(url)
        scheme, host, port = _origin(url)
        target = parsed.path or "/"
        if parsed.query:
            target += "?" + parsed.query
        if self.proxy is not None:
            proxy_host = self.proxy.hostname or ""
            proxy_port = self.proxy.port or 3128
            if scheme == "https":
                conn: http.client.HTTPConnection = http.client.HTTPSConnection(
                    proxy_host, proxy_port, timeout=self.timeout, context=self._ssl_context(registry)
                )
                conn.set_tunnel(host, port)
                return conn, target
            return http.client.HTTPConnection(proxy_host, proxy_port, timeout=self.timeout), url
        if scheme == "https":
            return (
                http.client.HTTPSConnection(host, port, timeout=self.timeout, context=self._ssl_context(registry)),
                target,
            )
        return http.client.HTTPConnection(host, port, timeout=self.timeout), target

    def _send(self, registry: RegistryConfig, method: str, url: str, headers: Mapping[str, str]) -> Response:
        """One request with redirects followed; Authorization never leaves the
        registry's origin."""
        hops = 0
        headers = dict(headers)
        while True:
            conn, target = self._connect(url, registry)
            try:
                conn.request(method, target, headers={"User-Agent": USER_AGENT, **headers})
                resp = conn.getresponse()
            except (OSError, http.client.HTTPException) as error:
                conn.close()
                raise UpstreamError(502, "UNAVAILABLE", f"upstream {registry.key}: {type(error).__name__}: {error}") from None
            with self._lock:
                self.stats["requests"] += 1
            if resp.status in REDIRECTS and resp.getheader("location"):
                location = resp.getheader("location") or ""
                resp.read()
                conn.close()
                hops += 1
                if hops > self.max_redirects:
                    raise UpstreamError(502, "UNAVAILABLE", f"upstream {registry.key}: too many redirects")
                new_url = urllib.parse.urljoin(url, location)
                if _origin(new_url)[0] not in ("http", "https"):
                    raise UpstreamError(502, "UNAVAILABLE", "upstream redirect to an unsupported scheme")
                if _origin(new_url) != registry.origin:
                    headers = {k: v for k, v in headers.items() if k.lower() != "authorization"}
                if resp.status == 303 and method != "HEAD":
                    method = "GET"
                url = new_url
                continue
            return Response(conn, resp, url)

    # -- tokens ------------------------------------------------------------------------

    def _basic(self, registry: RegistryConfig) -> str:
        raw = f"{registry.username}:{registry.password}".encode()
        return "Basic " + base64.b64encode(raw).decode()

    def _cached_token(self, key: str, scope: str) -> tuple[str, bool] | None:
        with self._lock:
            found = self._tokens.get((key, scope))
        if found and found[1] > time.monotonic():
            return found[0], found[2]
        return None

    def _fetch_token(self, registry: RegistryConfig, params: dict[str, str], scope: str) -> tuple[str, bool]:
        """(token, fetched with the account) for ``scope``."""
        realm = params.get("realm")
        if not realm:
            raise UpstreamError(502, "UNAVAILABLE", f"upstream {registry.key}: auth challenge names no realm")
        query = {k: v for k, v in params.items() if k in ("service",)}
        query["scope"] = params.get("scope") or scope
        url = realm + ("&" if "?" in realm else "?") + urllib.parse.urlencode(query)
        headers: dict[str, str] = {}
        realm_scheme, realm_host, _ = _origin(realm)
        # The account goes only to the registry's own host or a listed token
        # host, and never over plain HTTP when the registry itself is HTTPS.
        trusted = (realm_host == registry.origin[1] or realm_host in registry.token_hosts) and (
            realm_scheme == "https" or registry.origin[0] == "http"
        )
        if registry.has_credentials and trusted:
            headers["Authorization"] = self._basic(registry)
        elif registry.require_auth:
            raise UpstreamError(
                502, "UNAVAILABLE",
                f"upstream {registry.key}: token realm {realm_scheme}://{realm_host} is not trusted for credentials",
            )
        with self._lock:
            self.stats["token_requests"] += 1
        resp = self._send(registry, "GET", url, headers)
        try:
            body = resp.read_all(1 << 20)
        finally:
            resp.close()
        if resp.status != 200:
            raise UpstreamError(
                502 if resp.status >= 500 else 403, "DENIED",
                f"upstream {registry.key}: token request returned {resp.status}",
            )
        try:
            data = json.loads(body)
        except ValueError:
            raise UpstreamError(502, "UNAVAILABLE", f"upstream {registry.key}: token response is not JSON") from None
        token = str(data.get("token") or data.get("access_token") or "")
        if not token:
            raise UpstreamError(502, "UNAVAILABLE", f"upstream {registry.key}: token response has no token")
        lifetime = float(data.get("expires_in") or 60)
        account = "Authorization" in headers
        entry = (token, time.monotonic() + max(10.0, lifetime - 30), account)
        with self._lock:
            # Under the challenge's scope and the gate's own, so the next
            # request of the repository finds it even when the two differ.
            self._tokens[(registry.key, query["scope"])] = entry
            self._tokens[(registry.key, scope)] = entry
            self.stats["authenticated_tokens" if account else "anonymous_tokens"] += 1
        return token, account

    # -- public --------------------------------------------------------------------------

    def open(
        self,
        key: str,
        method: str,
        path: str,
        headers: Mapping[str, str] | None = None,
        *,
        repository: str,
    ) -> Response:
        """``method`` on ``endpoint + path`` of registry ``key`` with auth.

        ``repository`` is the upstream repository path, for the pull scope.
        The caller closes the response.
        """
        registry = self.registries.get(key)
        if registry is None:
            raise UpstreamError(403, "DENIED", f"registry {key} is not configured")
        scope = f"repository:{repository}:pull"
        url = registry.endpoint + path
        base_headers = dict(headers or {})
        # One slot per upstream response, held until the caller closes it.
        if not self._slots.acquire(timeout=self.timeout):
            raise UpstreamError(503, "TOOMANYREQUESTS", "the gate's upstream connections are all busy")
        try:
            resp = self._authorized(registry, method, url, base_headers, scope)
        except BaseException:
            self._slots.release()
            raise
        resp._on_close = self._slots.release
        return resp

    def _authorized(
        self, registry: RegistryConfig, method: str, url: str, base_headers: dict[str, str], scope: str
    ) -> Response:
        cached = self._cached_token(registry.key, scope)
        first = dict(base_headers)
        if cached:
            first["Authorization"] = f"Bearer {cached[0]}"
        resp = self._send(registry, method, url, first)
        if resp.status != 401:
            resp.auth = ("account" if cached[1] else "anonymous") if cached else "none"
            return resp
        challenge = resp.header("www-authenticate") or ""
        if method != "HEAD":
            resp.read()
        resp.close()
        scheme, params = _challenge(challenge)
        retry = dict(base_headers)
        if scheme == "bearer":
            token, account = self._fetch_token(registry, params, scope)
            retry["Authorization"] = f"Bearer {token}"
            auth = "account" if account else "anonymous"
        elif scheme == "basic" and registry.has_credentials:
            retry["Authorization"] = self._basic(registry)
            auth = "account"
        else:
            raise UpstreamError(403, "DENIED", f"upstream {registry.key} requires credentials the gate does not hold")
        resp = self._send(registry, method, url, retry)
        if resp.status == 401:
            resp.close()
            raise UpstreamError(403, "DENIED", f"upstream {registry.key} refused the gate's credentials")
        resp.auth = auth
        return resp
