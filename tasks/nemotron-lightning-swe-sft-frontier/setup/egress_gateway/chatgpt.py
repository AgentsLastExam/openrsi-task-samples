"""ChatGPT subscription login of the agent route (agent.auth = "chatgpt", provider openai).

The gateway owns a private copy of a Codex CLI login file (the auth.json
layout: auth_mode, tokens.id_token, tokens.access_token, tokens.refresh_token,
tokens.account_id, last_refresh). The copy lies inside the gateway's state
directory, outside the directories a route serves and outside the transcript;
it is mode 600, owned by the gateway's user, in a directory that group and
others cannot write. From the moment it is copied in, the gateway is the only
party that uses or refreshes that login: the refresh token rotates, so a
second user of the original file would invalidate the gateway's copy (or the
other way round).

Upstream requests carry Authorization: Bearer <access token> and
chatgpt-account-id. The access token is read at call time, never at
configuration load. It is renewed

* proactively by a timer of the gateway process (so it also fires while Work
  is paused) once the access token is within refresh_margin_sec of its
  expiry (at most half its lifetime), and
* reactively when the provider answers 401: one refresh, then the request is
  sent once more; a token refreshed moments ago that is refused again is not
  refreshed a second time (the 401 goes to the client).

One process only: the store holds an exclusive POSIX lock on a sibling
lock file (auth_file + ".lock", coherent across the nodes of a cluster file
system) for its whole life, and a second gateway on the same login file
refuses to start. check and chatgpt-status read the file without the lock
and never refresh. SIGUSR1 to the serving gateway forces one refresh (an
operator check that refreshing works).

Refreshes are single flight (concurrent callers wait for the one in
progress, also when the caller that started it went away) and use Codex's
own request: POST refresh_url with the JSON body client_id, grant_type
refresh_token and refresh_token, no scope. The rotated tokens are kept in
memory at once and written back atomically (a new mode 600 file, fsync,
rename, fsync of the directory) in a worker thread, one write at a time, keeping
every other field of the file. A refresh token the server refuses (expired, reused,
revoked, or any 401) marks the login dead: no further refresh is tried, the
access token is used until it expires or is refused, then requests get 401
d153_upstream_auth. A transient failure (network, 5xx, 429, a challenge page)
backs off from 30 s to 15 min (truncated or malformed answers count as
transient). When the request sent again with a just refreshed token is
refused once more (an outage or an account flag that a refresh does not
cure), reactive refreshes pause for 5 min, doubling up to 1 h, until the
provider answers a request with 2xx again.

Nothing here logs or prints a token: the events log and the status show the
access token's expiry (UTC and KST), last_refresh, the plan type and whether
an account id and a refresh token are present. Rate limit headers of the
provider's answers (used percent, window, reset) are logged as chatgpt_usage
at most every usage_log_sec, and a 429 as chatgpt_rate_limited.
"""
from __future__ import annotations

import asyncio
import base64
import datetime as _dt
import errno
import fcntl
import json
import os
import socket
import re
import secrets
import stat
import time
from pathlib import Path

from .wire import Headers, HttpError

DEFAULT_REFRESH_URL = "https://auth.openai.com/oauth/token"
# The public OAuth client id of the Codex CLI (its refresh request names it).
DEFAULT_CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"
DEFAULT_MARGIN_SEC = 86400.0
# What the Codex CLI 0.162.1 sends with its own refresh request besides the body.
DEFAULT_REFRESH_HEADERS = {"originator": "codex_exec", "User-Agent": "codex_exec/0.162.1"}
# Agent paths of the ChatGPT Codex backend: Responses (HTTP and WebSocket), compaction, the model catalog.
CHATGPT_PATHS = [r"^responses$", r"^responses/compact$", r"^models$"]
# The methods each of them takes (the WebSocket upgrade of responses is a GET as well); others answer 405.
CHATGPT_METHODS = {"responses": ("POST",), "responses/compact": ("POST",), "models": ("GET",)}
AUTH_CLAIM = "https://api.openai.com/auth"
# Error codes of a refresh token the server will never accept again.
PERMANENT_CODES = frozenset({"refresh_token_expired", "refresh_token_reused", "refresh_token_invalidated",
                             "invalid_grant"})
KST = _dt.timezone(_dt.timedelta(hours=9))
EXPIRY_SKEW_SEC = 60.0      # an access token this close to its expiry is refreshed before use
FRESH_SEC = 60.0            # a token refreshed this recently that is refused again is not refreshed again
CHECK_SEC = 300.0           # the timer looks at the token at least this often
MIN_PROACTIVE_GAP_SEC = 300.0
BACKOFF_FIRST_SEC = 30.0
BACKOFF_MAX_SEC = 900.0
COOLDOWN_FIRST_SEC = 300.0  # reactive refreshes pause this long after a refresh that did not cure a 401
COOLDOWN_MAX_SEC = 3600.0
LOCK_SUFFIX = ".lock"
SAFE_CODE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
USAGE_HEADER = re.compile(r"^x-codex-[a-z0-9-]*(?:used-percent|window-minutes|reset-at|reset-after-seconds|"
                          r"limit[a-z-]*|unlimited|balance)$")


class AuthFileError(Exception):
    """The login file is missing, unsafe or malformed (the message never names the file or a value)."""


class RefreshError(Exception):
    def __init__(self, message, *, permanent=False, status=None, code=None):
        super().__init__(message)
        self.permanent = permanent
        self.status = status
        self.code = code


class Settings:
    def __init__(self, *, refresh_url=DEFAULT_REFRESH_URL, client_id=DEFAULT_CLIENT_ID, margin=DEFAULT_MARGIN_SEC,
                 timeout=60.0, headers=None, routing_hint=True, usage_log_sec=300.0):
        self.refresh_url = refresh_url
        self.client_id = client_id
        self.margin = float(margin)
        self.timeout = float(timeout)
        self.headers = dict(DEFAULT_REFRESH_HEADERS if headers is None else headers)
        self.routing_hint = bool(routing_hint)
        self.usage_log_sec = float(usage_log_sec)


# The login file.

def jwt_claims(token):
    """The payload claims of a JWT (unverified), or {}."""
    if not isinstance(token, str):
        return {}
    parts = token.split(".")
    if len(parts) < 2:
        return {}
    try:
        raw = base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4))
        claims = json.loads(raw)
    except (ValueError, UnicodeDecodeError, RecursionError):
        return {}
    return claims if isinstance(claims, dict) else {}


def _auth_claim(tokens, name):
    for key in ("id_token", "access_token"):
        claim = jwt_claims(tokens.get(key)).get(AUTH_CLAIM)
        if isinstance(claim, dict) and isinstance(claim.get(name), str) and claim[name]:
            return claim[name]
    return None


def account_id(tokens):
    value = tokens.get("account_id")
    if isinstance(value, str) and value:
        return value
    return _auth_claim(tokens, "chatgpt_account_id")


def expiry(tokens):
    """(exp, iat) of the access token in seconds since the epoch; None where the token does not say."""
    claims = jwt_claims(tokens.get("access_token"))
    exp, iat = claims.get("exp"), claims.get("iat")
    ok = lambda v: type(v) in (int, float) and v > 0  # noqa: E731
    return (float(exp) if ok(exp) else None), (float(iat) if ok(iat) else None)


def validate(data):
    if not isinstance(data, dict) or not isinstance(data.get("tokens"), dict):
        raise AuthFileError("the ChatGPT login file holds no tokens object")
    if data.get("auth_mode") not in (None, "chatgpt"):
        raise AuthFileError("the ChatGPT login file is not a ChatGPT login (auth_mode)")
    tokens = data["tokens"]
    for key in ("access_token", "refresh_token"):
        if not isinstance(tokens.get(key), str) or not tokens[key].strip():
            raise AuthFileError(f"the ChatGPT login file has no tokens.{key}")
    if not account_id(tokens):
        raise AuthFileError("the ChatGPT login file names no account id (tokens.account_id or the id token claim)")
    return data


def load_auth_file(path):
    """The parsed login file after the ownership, mode and content checks."""
    path = Path(path)
    try:
        info = os.lstat(path)
        parent = os.stat(path.parent)
    except OSError as exc:
        raise AuthFileError(f"cannot read the ChatGPT login file: {exc.strerror or type(exc).__name__}") from None
    if not stat.S_ISREG(info.st_mode):
        raise AuthFileError("the ChatGPT login file is not a regular file (no link, no device)")
    if info.st_uid != os.getuid():
        raise AuthFileError("the ChatGPT login file is not owned by the gateway's user")
    if info.st_mode & 0o077:
        raise AuthFileError("the ChatGPT login file must be mode 600")
    if parent.st_mode & 0o022:
        raise AuthFileError("the directory of the ChatGPT login file must not be writable by group or others")
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise AuthFileError(f"cannot read the ChatGPT login file: {exc.strerror or type(exc).__name__}") from None
    try:
        data = json.loads(raw)
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise AuthFileError("the ChatGPT login file is not JSON") from None
    return validate(data)


def write_auth_file(path, data):
    """Replace the login file atomically: a new mode 600 file, fsync, rename, fsync of the directory."""
    path = Path(path)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            out.write(json.dumps(data, indent=2) + "\n")
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    try:
        dfd = os.open(path.parent, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(dfd)
    except OSError:
        pass
    finally:
        os.close(dfd)


def acquire_lock(path):
    """Hold an exclusive lock on <login file>.lock for the life of the process; returns its descriptor.

    POSIX record locks (lockf) are coherent across the nodes of a cluster file system such as GPFS, so a
    second gateway on any node refuses to start while the first one lives.
    """
    lock = Path(path).with_name(Path(path).name + LOCK_SUFFIX)
    try:
        fd = os.open(lock, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    except OSError as exc:
        raise AuthFileError(f"cannot open the lock file of the ChatGPT login: {exc.strerror or type(exc).__name__}") from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise AuthFileError("the lock file of the ChatGPT login must be a mode 600 regular file of the gateway's user")
        try:
            fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EAGAIN):
                raise AuthFileError("another gateway process holds this ChatGPT login (its lock file is locked); "
                                    "stop that gateway and wait for its stop event first") from None
            raise AuthFileError(f"cannot lock the ChatGPT login: {exc.strerror or type(exc).__name__}") from None
        os.ftruncate(fd, 0)
        os.write(fd, f"{socket.gethostname()} {os.getpid()}\n".encode())
    except BaseException:
        os.close(fd)
        raise
    return fd


def utc_text(ts):
    return _dt.datetime.fromtimestamp(ts, _dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def kst_text(ts):
    return _dt.datetime.fromtimestamp(ts, KST).strftime("%Y-%m-%d %H:%M KST")


def describe(data, now=None):
    """What may be shown of a login: expiry, last_refresh, plan type, presence flags. Never a value."""
    now = time.time() if now is None else now
    tokens = data.get("tokens") or {}
    exp, _ = expiry(tokens)
    last = data.get("last_refresh")
    plan = _auth_claim(tokens, "chatgpt_plan_type")
    return {"access_expires_utc": utc_text(exp) if exp else None, "access_expires_kst": kst_text(exp) if exp else None,
            "access_seconds_left": int(exp - now) if exp else None,
            "last_refresh": last if isinstance(last, str) and re.fullmatch(r"[0-9TZ:.+-]{10,40}", last) else None,
            "plan_type": plan if plan and SAFE_CODE.match(plan) else None,
            "account_id_present": bool(account_id(tokens)),
            "refresh_token_present": bool(isinstance(tokens.get("refresh_token"), str) and tokens["refresh_token"])}


def _error_code(raw):
    try:
        obj = json.loads(raw)
    except (ValueError, UnicodeDecodeError, RecursionError):
        return None
    if not isinstance(obj, dict):
        return None
    err = obj.get("error")
    code = err if isinstance(err, str) else ((err.get("code") or err.get("type")) if isinstance(err, dict) else None)
    if code is None and isinstance(obj.get("code"), str):
        code = obj["code"]
    return code if isinstance(code, str) and SAFE_CODE.match(code) else None


def _now_rfc3339(ts):
    return _dt.datetime.fromtimestamp(ts, _dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


# The gateway's token store.

class TokenStore:
    def __init__(self, path, settings, upstream, log, *, clock=time.time):
        self.path = Path(path)
        self.settings = settings
        self.upstream = upstream
        self.log = log
        self.clock = clock
        self.lock_fd = acquire_lock(self.path)  # before the first read: one process owns the login
        try:
            self.data = load_auth_file(self.path)
        except BaseException:
            os.close(self.lock_fd)
            raise
        self.lock = asyncio.Lock()
        self.persist_lock = asyncio.Lock()
        self.generation = 0         # bumped with every change of self.data
        self.written = 0            # the generation last written back
        self.cooldown_until = 0.0   # reactive refreshes paused until then
        self.cooldown_sec = 0.0
        self.suppressed_logged = 0.0
        self.inflight = None
        self.task = None
        self.dead = None
        self.persist_pending = False
        self.refreshes = 0
        self.failures = 0
        self.backoff_until = 0.0
        self.last_attempt = 0.0
        self.refreshed_at = None
        self.usage = {}
        self.usage_logged = 0.0
        self.limited_logged = 0.0

    # Values (never logged).

    @property
    def tokens(self):
        return self.data["tokens"]

    @property
    def access_token(self):
        return self.tokens["access_token"]

    @property
    def account_id(self):
        return account_id(self.tokens)

    def status(self):
        out = describe(self.data, self.clock())
        now = self.clock()
        out.update(dead=self.dead, refreshes=self.refreshes, persist_pending=self.persist_pending,
                   backoff_sec=max(0, int(self.backoff_until - now)) or None,
                   reactive_cooldown_sec=max(0, int(self.cooldown_until - now)) or None)
        return out

    def _expired(self, now):
        exp, _ = expiry(self.tokens)
        return exp is not None and exp - now <= EXPIRY_SKEW_SEC

    def due_at(self):
        """When the timer refreshes: margin before the expiry, at most half the token's lifetime; None if unknown."""
        exp, iat = expiry(self.tokens)
        if exp is None:
            return None
        margin = self.settings.margin
        if iat is not None and exp > iat:
            margin = min(margin, (exp - iat) / 2)
        return exp - margin

    # Use.

    async def credential(self):
        """(access token, account id) for one upstream request; refreshes first when the token has expired."""
        if self._expired(self.clock()):
            await self.refresh("expired")
        return self.access_token, self.account_id

    async def refresh(self, reason, failed_token=None):
        """Single flight refresh. True when a newer token is in place; False when a fresh token was refused again."""
        async with self.lock:
            if self.inflight is not None and not self.inflight.done():
                await asyncio.wait({self.inflight})  # started by a caller that went away
            now = self.clock()
            if failed_token is not None and failed_token != self.access_token:
                return True  # renewed while this caller waited
            if reason == "expired" and (not self._expired(now) or (
                    self.refreshed_at is not None and now - self.refreshed_at < FRESH_SEC)):
                return True  # renewed meanwhile, or a token just issued that looks expired here (clock skew)
            if reason == "proactive" and not (self.due_at() is not None and self.due_at() <= now):
                return True
            if self.dead:
                raise RefreshError("the refresh token was refused earlier", permanent=True, code=self.dead)
            if failed_token is not None and self.refreshed_at is not None and now - self.refreshed_at < FRESH_SEC:
                return False
            if failed_token is not None and now < self.cooldown_until:
                if now - self.suppressed_logged >= 60:
                    self.suppressed_logged = now
                    self.log("chatgpt_refresh_suppressed", reason=reason,
                             cooldown_left_sec=int(self.cooldown_until - now))
                return False
            if now < self.backoff_until:
                raise RefreshError("refresh is backing off after a failure", code="backoff")
            task = asyncio.get_running_loop().create_task(self._refresh_once(reason))
            task.add_done_callback(lambda t: t.cancelled() or t.exception())  # retrieved even if its caller went away
            self.inflight = task
            await asyncio.wait({task})
            return task.result()

    async def _refresh_once(self, reason):
        cfg = self.settings
        started = self.clock()
        self.last_attempt = started
        body = json.dumps({"client_id": cfg.client_id, "grant_type": "refresh_token",
                           "refresh_token": self.tokens["refresh_token"]}).encode()
        headers = Headers([("Content-Type", "application/json"), ("Accept", "application/json")])
        for key, value in cfg.headers.items():
            headers.set(key, value)
        headers.set("Accept-Encoding", "identity")
        try:
            resp = await self.upstream.request("POST", cfg.refresh_url, headers, body, timeout=cfg.timeout)
            try:
                raw = await asyncio.wait_for(resp.read(1 << 20), cfg.timeout)
            finally:
                resp.close()
        except (OSError, asyncio.TimeoutError, ConnectionError, HttpError, EOFError, asyncio.LimitOverrunError,
                ValueError) as exc:  # EOFError covers a truncated chunked answer (IncompleteReadError)
            raise self._fail(reason, None, None, error=type(exc).__name__) from None
        if resp.status != 200:
            code = _error_code(raw)
            raise self._fail(reason, resp.status, code, permanent=resp.status == 401 or code in PERMANENT_CODES)
        try:
            obj = json.loads(raw)
        except (ValueError, UnicodeDecodeError, RecursionError):
            obj = None
        if not isinstance(obj, dict) or not isinstance(obj.get("access_token"), str) or not obj["access_token"]:
            raise self._fail(reason, 200, None, error="no access token in the answer")
        now = self.clock()
        tokens = dict(self.tokens)
        tokens["access_token"] = obj["access_token"]
        rotated = isinstance(obj.get("refresh_token"), str) and bool(obj["refresh_token"])
        if rotated:
            tokens["refresh_token"] = obj["refresh_token"]
        if isinstance(obj.get("id_token"), str) and obj["id_token"]:
            tokens["id_token"] = obj["id_token"]
        if not (isinstance(tokens.get("account_id"), str) and tokens["account_id"]):
            found = account_id(tokens)
            if found:
                tokens["account_id"] = found
        data = dict(self.data)
        data["tokens"] = tokens
        data["last_refresh"] = _now_rfc3339(now)
        self.data = data
        self.generation += 1
        self.refreshes += 1
        self.failures = 0
        self.backoff_until = 0.0
        self.refreshed_at = now
        persisted = await self._persist()
        exp, _ = expiry(tokens)
        self.log("chatgpt_refresh", reason=reason, ok=True, rotated=rotated, persisted=persisted,
                 access_expires_utc=utc_text(exp) if exp else None, access_expires_kst=kst_text(exp) if exp else None,
                 ms=round(1000 * (now - started), 1))
        return True

    def _fail(self, reason, status, code, *, permanent=False, error=None):
        """Note a failed refresh; returns the RefreshError to raise."""
        if permanent:
            self.dead = code or f"http_{status}"
            self.log("chatgpt_refresh", reason=reason, ok=False, permanent=True, status=status, code=code)
            return RefreshError("the refresh token was refused", permanent=True, status=status, code=code)
        self.failures += 1
        delay = min(BACKOFF_MAX_SEC, BACKOFF_FIRST_SEC * 2 ** (self.failures - 1))
        self.backoff_until = self.clock() + delay
        self.log("chatgpt_refresh", reason=reason, ok=False, permanent=False, status=status, code=code, error=error,
                 retry_in=delay)
        return RefreshError("the refresh failed", status=status, code=code)

    async def _persist(self):
        """Write self.data back, one write at a time; a newer generation that arrived meanwhile is written too."""
        async with self.persist_lock:
            while self.written != self.generation or self.persist_pending:
                generation, data = self.generation, self.data
                try:
                    await asyncio.to_thread(write_auth_file, self.path, data)
                except OSError as exc:
                    self.persist_pending = True
                    self.log("chatgpt_persist_failed", error=exc.strerror or type(exc).__name__)
                    return False
                self.written = generation
                if self.generation != generation:
                    continue  # rotated again while this write ran: write the newer tokens
                if self.persist_pending:
                    self.log("chatgpt_persisted")
                self.persist_pending = False
            return True

    # Signals of the provider's answers.

    def note_response(self, status, headers):
        usage = {k.lower(): v[:64] for k, v in headers.items if USAGE_HEADER.match(k.lower())}
        now = self.clock()
        if 200 <= status < 300 and self.cooldown_sec:
            self.cooldown_sec, self.cooldown_until = 0.0, 0.0  # the login works again
        if usage:
            self.usage = usage
        if status == 429:
            if now - self.limited_logged >= 60:
                self.limited_logged = now
                self.log("chatgpt_rate_limited", status=status, usage=usage or None)
        elif usage and now - self.usage_logged >= self.settings.usage_log_sec:
            self.usage_logged = now
            self.log("chatgpt_usage", usage=usage)

    def refused_after_refresh(self):
        """A request sent with a just refreshed token was refused again: pause reactive refreshes (5 min doubling to 1 h)."""
        now = self.clock()
        self.cooldown_sec = COOLDOWN_FIRST_SEC if not self.cooldown_sec else min(COOLDOWN_MAX_SEC, 2 * self.cooldown_sec)
        self.cooldown_until = now + self.cooldown_sec
        self.log("chatgpt_refresh_suppressed", reason="refused_after_refresh", cooldown_sec=int(self.cooldown_sec))

    async def force_refresh(self):
        """SIGUSR1: one refresh now, whatever the expiry (dead logins and back off still apply)."""
        try:
            await self.refresh("operator")
        except RefreshError:
            pass  # logged as chatgpt_refresh

    # The timer.

    def start(self):
        if self.task is None:
            self.task = asyncio.get_running_loop().create_task(self.run())

    async def run(self):
        while True:
            try:
                now = self.clock()
                if self.persist_pending:
                    await self._persist()
                due = self.due_at() if not self.dead else None
                wait = CHECK_SEC if due is None else min(CHECK_SEC, due - now)
                if due is not None:
                    wait = max(wait, self.backoff_until - now, self.last_attempt + MIN_PROACTIVE_GAP_SEC - now)
                if self.persist_pending:
                    wait = min(wait, 30.0)
                if wait > 0:
                    await asyncio.sleep(wait)
                    continue
                try:
                    await self.refresh("proactive")
                except RefreshError:
                    pass
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001  (the timer must outlive one bad turn)
                self.log("chatgpt_internal_error", error=type(exc).__name__)
                await asyncio.sleep(60)

    async def close(self):
        if self.task is not None:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            self.task = None
        if self.inflight is not None and not self.inflight.done():
            await asyncio.wait({self.inflight}, timeout=self.settings.timeout + 10)
        if self.persist_pending or self.written != self.generation:
            await self._persist()
        if self.lock_fd is not None:
            os.close(self.lock_fd)  # releases the lock: the next gateway may take the login
            self.lock_fd = None
