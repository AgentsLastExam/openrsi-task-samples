"""Verify mirror, Judge side (DESIGN_v3 5.6, interface I4, work package 5).

The SWE-bench Verified verifier (the task's ``tests/test.sh``) downloads at
grade time: the build backends of ``pip install -e .`` under build
isolation, the parser closure of ``uv run parser.py`` (swebench 4.0.3,
datasets 2.16.1, fastcore<1.11) and, inside swebench's ``make_test_spec``,
the instance's ``requirements.txt`` or ``environment.yml`` from
``raw.githubusercontent.com``. An offline verify sandbox gets exactly those
bytes from a frozen mirror on loopback instead:

* ``environment/locks/verify-mirror.lock`` (made by
  ``setup/build_mirror_lock.py``) names every file with its sha256, size,
  ``Requires-Python``, upload time at or before the cutoff and the
  instances that need it, plus the recorded GitHub raw responses;
* ``archive_for(instance_id)`` builds the instance's archive from the
  mirror directory (each file checked against the lock): PEP 503 pages
  with ``data-requires-python`` and ``#sha256=``, the files, and for an
  instance whose parser fetches from GitHub raw the recorded responses and
  a throwaway TLS certificate made in this process;
* ``pymirrord.py`` (beside this file) serves the unpacked archive in the
  sandbox (``python3.11 -I -S``, static, loopback only);
* ``verify_env(port, instance_id, network=...)`` is the environment of the
  verify process only: the pip and uv index variables, uv's managed Python
  mirror and, for GitHub raw instances in an offline verify sandbox only,
  ``HTTPS_PROXY`` to the loopback server plus ``REQUESTS_CA_BUNDLE`` naming
  the throwaway CA. A ``public`` verify sandbox (decision 8) reaches GitHub
  raw itself, as the reference does, and gets no proxy: the loopback
  server refuses every other host, which would break the tests that need
  the internet there. Agent sandboxes never get any of it.

The certificate authority is generated per process with the standard
library (RSA 2048, SHA-256), its private key is never written anywhere,
and it is trusted only through ``REQUESTS_CA_BUNDLE`` of the verify
process; it signs one leaf for the recorded hosts.

Recorded web replay (decision 13, Work's dev verify only). Four mini
instances (sphinx-doc 7985, 10435, 8269 and 8475) run official tests that
reach public hosts; the Judge verifies them with network ``public``. For
Work, whose sandboxes have network ``none``, their HTTP and HTTPS exchanges
were recorded in online runs (``setup/build_mirror_lock.py web-record``)
and are kept as replay archives in a web replay directory
(``environment/web-replay``: ``index.json``, one ``<instance>.json`` per
instance and the in sandbox server ``webreplayd.py``). A mirror made with
``web_replay_dir`` (only the dev backend passes it) adds, for an instance
in that index, ``webreplay/`` to its archive: the server, the instance's
recording (sha256 checked against the index) and a throwaway TLS
certificate for the recorded hosts. For such an instance in an offline
verify sandbox, ``verify_env`` routes every non loopback HTTP and HTTPS
request of the verify process through that server
(``web_replay_env``: ``HTTP_PROXY``, ``HTTPS_PROXY``, ``NO_PROXY``
loopback, and the throwaway CA in ``REQUESTS_CA_BUNDLE`` and
``SSL_CERT_FILE``), and ``services_for`` names the server the backend
starts on the port after the index port. A request outside the recording
gets a fixed error (status 502). The recorder (``webreplayd.py record``)
ran under exactly the same variables, so the verifier's own GitHub raw
fetches of such an instance are part of its recording.
"""

from __future__ import annotations

import base64
import contextvars
import datetime as _dt
import hashlib
import html
import io
import ipaddress
import json
import math
import os
import re
import secrets
import tarfile
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import quote, urlsplit

FORMAT = 1
KIND = "d153-verify-mirror-lock"
LOCK_NAME = "verify-mirror.lock"
DEFAULT_PORT = 24690
REMOTE_ROOT = "/opt/d153/mirror"
REMOTE_DAEMON = "/opt/d153/pymirrord.py"
SANDBOX_PYTHON = "/opt/miniconda3/bin/python3.11"
LOOPBACK_NO_PROXY = "127.0.0.1,localhost,::1"
NETWORKS = ("none", "public")  # the verify sandbox networks of the backend
TLS_DAYS = 30
MAX_CACHED = 4  # archives are about 105 MB each (the parser closure dominates)
PRUNE_AFTER_SEC = 120  # the backend uploads an archive within seconds of asking for it
ARCHIVE_MTIME = 1784726171  # the cutoff T, 2026-07-22T13:16:11Z, for stable archive bytes
# Recorded web replay (decision 13): the directory layout, the archive and
# index formats, and the in sandbox server (one port after the index port).
WEB_REPLAY_FORMAT = 1
WEB_REPLAY_KIND = "d153-web-replay"
WEB_REPLAY_INDEX_KIND = "d153-web-replay-index"
WEB_REPLAY_INDEX = "index.json"
WEB_REPLAY_DAEMON = "webreplayd.py"
WEB_REPLAY_SUBDIR = "webreplay"
WEB_REPLAY_READY = "/__d153/ready"
_NORMALIZE = re.compile(r"[-_.]+")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_HOST_PORT = re.compile(r"^[a-z0-9]([a-z0-9.-]*[a-z0-9])?:[0-9]{1,5}$")
_INSTANCE = re.compile(r"^[A-Za-z0-9_.-]+$")
_CURRENT: contextvars.ContextVar[str | None] = contextvars.ContextVar("d153_pymirror_instance", default=None)


class MirrorError(RuntimeError):
    """The lock or the mirror directory cannot serve a request (fail closed)."""


def normalize(name: str) -> str:
    """PEP 503 project name normalization."""
    return _NORMALIZE.sub("-", name).lower()


def sha256_file(path: str | os.PathLike) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


# == the lock ==


def check_lock(lock: dict) -> dict:
    """Structural checks of a parsed lock; returns it or raises MirrorError."""
    if not isinstance(lock, dict) or lock.get("format") != FORMAT or lock.get("kind") != KIND:
        raise MirrorError("not a verify mirror lock of format 1")
    for key in ("cutoff", "files", "ghraw", "python_downloads", "instances"):
        if key not in lock:
            raise MirrorError(f"lock has no {key!r}")
    for name, item in lock["files"].items():
        if "/" in name or name in (".", "..") or not _SHA256.match(str(item.get("sha256", ""))):
            raise MirrorError(f"bad file entry {name!r}")
        if not isinstance(item.get("size"), int) or not item.get("project"):
            raise MirrorError(f"bad file entry {name!r}")
    for url, item in lock["ghraw"].items():
        parts = urlsplit(url)
        if parts.scheme != "https" or not parts.hostname or not _SHA256.match(str(item.get("sha256", ""))):
            raise MirrorError(f"bad GitHub raw entry {url!r}")
        if not isinstance(item.get("status"), int) or ".." in urlsplit(normalize_url(url)).path.split("/"):
            raise MirrorError(f"bad GitHub raw entry {url!r}")
    for project, item in (lock.get("index_only") or {}).items():
        if project != normalize(project) or any("/" in f.get("filename", "/") or not _SHA256.match(str(f.get("sha256", "")))
                                               for f in item.get("files", [])):
            raise MirrorError(f"bad index only page {project!r}")
    for rel, item in lock["python_downloads"].items():
        if rel.startswith("/") or ".." in rel.split("/") or not _SHA256.match(str(item.get("sha256", ""))):
            raise MirrorError(f"bad Python download entry {rel!r}")
    parser = (lock.get("parser") or {}).get("files", [])
    unknown = [f for f in parser if f not in lock["files"]]
    if unknown:
        raise MirrorError(f"parser closure names unknown files {unknown[:3]}")
    for iid, entry in lock["instances"].items():
        missing = [f for f in entry.get("files", []) if f not in lock["files"]]
        missing += [u for u in entry.get("ghraw", []) if u not in lock["ghraw"]]
        missing += [p for p in entry.get("python", []) if p not in lock["python_downloads"]]
        if missing:
            raise MirrorError(f"{iid}: lock names unknown entries {missing[:3]}")
    return lock


def load_lock(path: str | os.PathLike) -> dict:
    return check_lock(json.loads(Path(path).read_text()))


def remove_dot_segments(path: str) -> str:
    """RFC 3986 5.2.4 for an absolute path (what urllib3 sends for
    ``requests.get`` of a URL with ``..`` in it, as swebench builds for
    ``-r ../x.txt`` includes)."""
    out: list[str] = []
    for segment in path.split("/"):
        if segment == "..":
            if len(out) > 1:
                out.pop()
        elif segment != ".":
            out.append(segment)
    return "/".join(out) if out and out[0] == "" else "/" + "/".join(out)


def normalize_url(url: str) -> str:
    parts = urlsplit(url)
    path = remove_dot_segments(parts.path or "/")
    return f"{parts.scheme}://{parts.netloc}{path}" + (f"?{parts.query}" if parts.query else "")


def ghraw_relpath(url: str) -> str:
    """Where a recorded GitHub raw response lives below ``ghraw/``."""
    parts = urlsplit(normalize_url(url))
    return f"{parts.hostname}{parts.path}"


# == PEP 503 pages ==


def simple_page(project: str, entries: list[tuple[str, dict]]) -> bytes:
    """A PEP 503 project page; hrefs are relative (``../../files/<name>``)."""
    title = html.escape(project)
    lines = [
        "<!DOCTYPE html>",
        "<html>",
        '<head><meta name="pypi:repository-version" content="1.0">'
        f"<title>Links for {title}</title></head>",
        "<body>",
        f"<h1>Links for {title}</h1>",
    ]
    for name, item in sorted(entries):
        attrs = f'href="../../files/{quote(name)}#sha256={item["sha256"]}"'
        if item.get("requires_python"):
            attrs += f' data-requires-python="{html.escape(item["requires_python"], quote=True)}"'
        yanked = item.get("yanked")
        if yanked:
            reason = yanked if isinstance(yanked, str) else ""
            attrs += f' data-yanked="{html.escape(reason, quote=True)}"'
        lines.append(f"<a {attrs}>{html.escape(name)}</a><br/>")
    lines += ["</body>", "</html>", ""]
    return "\n".join(lines).encode("utf-8")


def root_page(projects: list[str]) -> bytes:
    lines = ["<!DOCTYPE html>", "<html>", "<head><title>Simple index</title></head>", "<body>"]
    lines += [f'<a href="{quote(p)}/">{html.escape(p)}</a><br/>' for p in sorted(projects)]
    lines += ["</body>", "</html>", ""]
    return "\n".join(lines).encode("utf-8")


# == throwaway TLS material (standard library only) ==

_SMALL_PRIMES: list[int] = []


def _small_primes(limit: int = 2000) -> list[int]:
    if not _SMALL_PRIMES:
        sieve = bytearray([1]) * limit
        sieve[0:2] = b"\x00\x00"
        for i in range(2, int(limit ** 0.5) + 1):
            if sieve[i]:
                sieve[i * i::i] = bytearray(len(sieve[i * i::i]))
        _SMALL_PRIMES.extend(i for i in range(limit) if sieve[i])
    return _SMALL_PRIMES


def _probable_prime(n: int, rounds: int = 40) -> bool:
    if n < 2:
        return False
    for p in _small_primes():
        if n % p == 0:
            return n == p
    d, s = n - 1, 0
    while d % 2 == 0:
        d //= 2
        s += 1
    for _ in range(rounds):
        x = pow(secrets.randbelow(n - 3) + 2, d, n)
        if x in (1, n - 1):
            continue
        for _ in range(s - 1):
            x = pow(x, 2, n)
            if x == n - 1:
                break
        else:
            return False
    return True


def _prime(bits: int) -> int:
    while True:
        candidate = secrets.randbits(bits) | (3 << (bits - 2)) | 1
        if _probable_prime(candidate):
            return candidate


def rsa_key(bits: int = 2048, e: int = 65537) -> dict:
    while True:
        p, q = _prime(bits // 2), _prime(bits // 2)
        phi = (p - 1) * (q - 1)
        n = p * q
        if p != q and math.gcd(e, phi) == 1 and n.bit_length() == bits:
            return {"n": n, "e": e, "d": pow(e, -1, phi), "p": p, "q": q}


def _der_len(n: int) -> bytes:
    if n < 0x80:
        return bytes([n])
    raw = n.to_bytes((n.bit_length() + 7) // 8, "big")
    return bytes([0x80 | len(raw)]) + raw


def _tlv(tag: int, body: bytes) -> bytes:
    return bytes([tag]) + _der_len(len(body)) + body


def _int(value: int) -> bytes:
    return _tlv(0x02, value.to_bytes(value.bit_length() // 8 + 1, "big"))


def _seq(*items: bytes) -> bytes:
    return _tlv(0x30, b"".join(items))


def _oid(dotted: str) -> bytes:
    parts = [int(x) for x in dotted.split(".")]
    body = bytearray()
    for value in [40 * parts[0] + parts[1]] + parts[2:]:
        chunk = [value & 0x7F]
        value >>= 7
        while value:
            chunk.append(0x80 | (value & 0x7F))
            value >>= 7
        body.extend(reversed(chunk))
    return _tlv(0x06, bytes(body))


def _bits(data: bytes, unused: int = 0) -> bytes:
    return _tlv(0x03, bytes([unused]) + data)


def _time(moment: _dt.datetime) -> bytes:
    if 1950 <= moment.year < 2050:
        return _tlv(0x17, moment.strftime("%y%m%d%H%M%SZ").encode())
    return _tlv(0x18, moment.strftime("%Y%m%d%H%M%SZ").encode())


def _name(common_name: str) -> bytes:
    return _seq(_tlv(0x31, _seq(_oid("2.5.4.3"), _tlv(0x0C, common_name.encode("utf-8")))))


def _ext(oid: str, value: bytes, critical: bool = False) -> bytes:
    return _seq(_oid(oid), *([_tlv(0x01, b"\xff")] if critical else []), _tlv(0x04, value))


def _spki(key: dict) -> tuple[bytes, bytes]:
    public = _seq(_int(key["n"]), _int(key["e"]))
    return _seq(_seq(_oid("1.2.840.113549.1.1.1"), b"\x05\x00"), _bits(public)), public


_SHA256_RSA = _seq(_oid("1.2.840.113549.1.1.11"), b"\x05\x00")
_DIGEST_INFO = bytes.fromhex("3031300d060960864801650304020105000420")


def _sign(key: dict, data: bytes) -> bytes:
    size = (key["n"].bit_length() + 7) // 8
    info = _DIGEST_INFO + hashlib.sha256(data).digest()
    block = b"\x00\x01" + b"\xff" * (size - 3 - len(info)) + b"\x00" + info
    return pow(int.from_bytes(block, "big"), key["d"], key["n"]).to_bytes(size, "big")


def _certificate(subject: str, issuer: str, key: dict, signer: dict, issuer_public: bytes,
                 extensions: list[bytes], not_before: _dt.datetime, not_after: _dt.datetime) -> bytes:
    spki, public = _spki(key)
    extensions = extensions + [
        _ext("2.5.29.14", _tlv(0x04, hashlib.sha1(public).digest())),
        _ext("2.5.29.35", _seq(_tlv(0x80, hashlib.sha1(issuer_public).digest()))),
    ]
    tbs = _seq(
        _tlv(0xA0, _int(2)),
        _int(secrets.randbits(63) | 1),
        _SHA256_RSA,
        _name(issuer),
        _seq(_time(not_before), _time(not_after)),
        _name(subject),
        spki,
        _tlv(0xA3, _seq(*extensions)),
    )
    return _seq(tbs, _SHA256_RSA, _bits(_sign(signer, tbs)))


def _pem(label: str, der: bytes) -> bytes:
    body = base64.b64encode(der).decode()
    lines = [body[i:i + 64] for i in range(0, len(body), 64)]
    return (f"-----BEGIN {label}-----\n" + "\n".join(lines) + f"\n-----END {label}-----\n").encode()


def _san(host: str) -> bytes:
    """A subjectAltName entry: iPAddress for an IP literal, else dNSName."""
    try:
        return _tlv(0x87, ipaddress.ip_address(host.strip("[]")).packed)
    except ValueError:
        return _tlv(0x82, host.encode("ascii"))


def _private_pem(k: dict) -> bytes:
    private = _seq(_int(0), _int(k["n"]), _int(k["e"]), _int(k["d"]), _int(k["p"]), _int(k["q"]),
                   _int(k["d"] % (k["p"] - 1)), _int(k["d"] % (k["q"] - 1)), _int(pow(k["q"], -1, k["p"])))
    return _pem("RSA PRIVATE KEY", private)


class Authority:
    """A throwaway certificate authority held in memory (its private key is
    never written anywhere) and one leaf key it certifies hosts with.

    ``issue(hosts)`` returns the PEM bytes of a server certificate for
    ``hosts`` followed by the CA certificate; ``leaf_key_pem`` is the leaf
    key (PKCS#1) and ``ca_pem`` the CA certificate. The web replay recorder
    keeps one for the life of its process and certifies each host it is
    asked to tunnel to; ``make_tls`` makes one for a single leaf and drops it.
    """

    def __init__(self, days: int = TLS_DAYS, now: _dt.datetime | None = None, label: str = "verify mirror") -> None:
        now = (now or _dt.datetime.now(_dt.timezone.utc)).replace(microsecond=0)
        self._start, self._end = now - _dt.timedelta(days=1), now + _dt.timedelta(days=days)
        self._key, self._leaf = rsa_key(), rsa_key()
        self.name = f"d153 {label} throwaway CA {secrets.token_hex(4)}"
        _, self._public = _spki(self._key)
        self.ca_der = _certificate(self.name, self.name, self._key, self._key, self._public, [
            _ext("2.5.29.19", _seq(_tlv(0x01, b"\xff")), critical=True),
            _ext("2.5.29.15", _bits(b"\x06", 1), critical=True),  # keyCertSign, cRLSign
        ], self._start, self._end)
        self.ca_pem = _pem("CERTIFICATE", self.ca_der)
        self.leaf_key_pem = _private_pem(self._leaf)

    def issue(self, hosts: list[str]) -> bytes:
        if not hosts:
            raise MirrorError("no host for the throwaway certificate")
        leaf = _certificate(hosts[0].strip("[]"), self.name, self._leaf, self._key, self._public, [
            _ext("2.5.29.19", _seq(), critical=True),
            _ext("2.5.29.15", _bits(b"\xa0", 5), critical=True),  # digitalSignature, keyEncipherment
            _ext("2.5.29.37", _seq(_oid("1.3.6.1.5.5.7.3.1"))),  # serverAuth
            _ext("2.5.29.17", _seq(*[_san(h) for h in hosts])),
        ], self._start, self._end)
        return _pem("CERTIFICATE", leaf) + self.ca_pem


def make_tls(hosts: list[str], days: int = TLS_DAYS, now: _dt.datetime | None = None,
             label: str = "verify mirror") -> dict[str, bytes]:
    """A throwaway CA and one server certificate for ``hosts``.

    Returns PEM bytes: ``ca.pem`` (the CA certificate), ``leaf.pem`` (the
    server certificate followed by the CA certificate) and ``leaf.key``
    (PKCS#1). The CA private key exists only inside this call.
    """
    if not hosts:
        raise MirrorError("no host for the throwaway certificate")
    authority = Authority(days, now, label)
    material = {"ca.pem": authority.ca_pem, "leaf.pem": authority.issue(hosts), "leaf.key": authority.leaf_key_pem}
    del authority
    return material


# == recorded web replay (decision 13) ==


def _check_headers(headers, what: str) -> None:
    if not isinstance(headers, list) or not all(
            isinstance(h, list) and len(h) == 2 and all(isinstance(x, str) for x in h) for h in headers):
        raise MirrorError(f"{what}: headers must be a list of [name, value] strings")


def check_web_replay(doc: dict, instance_id: str | None = None) -> dict:
    """Structural checks of one instance's replay archive (made by
    ``build_mirror_lock.py web-assemble``); returns it or raises."""
    if not isinstance(doc, dict) or doc.get("format") != WEB_REPLAY_FORMAT or doc.get("kind") != WEB_REPLAY_KIND:
        raise MirrorError("not a web replay archive of format 1")
    iid = doc.get("instance_id")
    if not isinstance(iid, str) or not _INSTANCE.match(iid) or (instance_id is not None and iid != instance_id):
        raise MirrorError(f"web replay archive names instance {iid!r}")
    tunnels = doc.get("tunnels")
    if not isinstance(tunnels, list) or not all(isinstance(t, str) and _HOST_PORT.match(t) for t in tunnels):
        raise MirrorError(f"{iid}: tunnels must be lower case host:port strings")
    seen = set()
    for item in doc.get("exchanges") or []:
        method, url = item.get("method"), item.get("url")
        parts = urlsplit(url) if isinstance(url, str) else None
        if not isinstance(method, str) or not method.isupper() or parts is None or parts.scheme not in ("http", "https") \
                or not parts.hostname or parts.fragment:
            raise MirrorError(f"{iid}: bad exchange {method!r} {url!r}")
        if parts.scheme == "https" and f"{parts.hostname}:{parts.port or 443}" not in tunnels:
            raise MirrorError(f"{iid}: {url} is not under a recorded tunnel")
        if (method, url) in seen:
            raise MirrorError(f"{iid}: {method} {url} listed twice")
        seen.add((method, url))
        responses = item.get("responses")
        if not isinstance(responses, list) or not responses:
            raise MirrorError(f"{iid}: {method} {url} has no response")
        for response in responses:
            if not isinstance(response, dict) or not isinstance(response.get("status"), int) \
                    or not isinstance(response.get("reason"), str):
                raise MirrorError(f"{iid}: {method} {url}: bad status line")
            _check_headers(response.get("headers"), f"{iid}: {method} {url}")
            try:
                body = base64.b64decode(response.get("body_b64") or "", validate=True)
            except ValueError:
                raise MirrorError(f"{iid}: {method} {url}: body is not base64") from None
            if hashlib.sha256(body).hexdigest() != response.get("body_sha256"):
                raise MirrorError(f"{iid}: {method} {url}: body does not match its sha256")
    return doc


def check_web_replay_index(index: dict) -> dict:
    if not isinstance(index, dict) or index.get("format") != WEB_REPLAY_FORMAT \
            or index.get("kind") != WEB_REPLAY_INDEX_KIND or not isinstance(index.get("instances"), dict):
        raise MirrorError("not a web replay index of format 1")
    for iid, entry in index["instances"].items():
        name = entry.get("file") if isinstance(entry, dict) else None
        if not _INSTANCE.match(iid) or name != f"{iid}.json" or not _SHA256.match(str(entry.get("sha256", ""))) \
                or not isinstance(entry.get("size"), int):
            raise MirrorError(f"bad web replay index entry {iid!r}")
        if not isinstance(entry.get("tunnels"), list) or not all(
                isinstance(t, str) and _HOST_PORT.match(t) for t in entry["tunnels"]):
            raise MirrorError(f"bad web replay index entry {iid!r}: tunnels")
    return index


def load_web_replay_index(web_replay_dir: str | os.PathLike) -> dict:
    path = Path(web_replay_dir) / WEB_REPLAY_INDEX
    try:
        return check_web_replay_index(json.loads(path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        raise MirrorError(f"no web replay index at {path}") from None
    except ValueError as error:
        if isinstance(error, MirrorError):
            raise
        raise MirrorError(f"{path}: {error}") from None


def web_replay_env(port: int, ca_path: str) -> dict[str, str]:
    """The variables a web replay (or its recording) adds to the verify
    process: every non loopback HTTP and HTTPS request goes to the loopback
    server on ``port``, which presents certificates of the throwaway CA at
    ``ca_path``; that CA is trusted only through these variables (requests
    reads ``REQUESTS_CA_BUNDLE``, the ssl module and OpenSSL clients
    ``SSL_CERT_FILE``)."""
    proxy = f"http://127.0.0.1:{int(port)}"
    return {
        "HTTP_PROXY": proxy, "http_proxy": proxy, "HTTPS_PROXY": proxy, "https_proxy": proxy,
        "NO_PROXY": LOOPBACK_NO_PROXY, "no_proxy": LOOPBACK_NO_PROXY,
        "REQUESTS_CA_BUNDLE": ca_path, "SSL_CERT_FILE": ca_path,
    }


def web_replay_port(port: int) -> int:
    return int(port) + 1


# == the mirror ==


class Mirror:
    """A mirror directory (made by ``build_mirror_lock.py fetch``) and its lock.

    Layout of ``mirror_dir``: ``files/<name>``, ``ghraw/<host>/<path>``,
    ``python/<release>/<name>`` and, unless ``lock_path`` is given,
    ``verify-mirror.lock``. ``web_replay_dir`` (Work's dev verify only)
    adds the recorded web replay of the instances in its index.
    """

    def __init__(self, mirror_dir: str | os.PathLike, lock_path: str | os.PathLike | None = None,
                 work_dir: str | os.PathLike | None = None,
                 web_replay_dir: str | os.PathLike | None = None) -> None:
        self.mirror_dir = Path(mirror_dir)
        self.web_replay_dir = Path(web_replay_dir) if web_replay_dir else None
        self.web_replay = load_web_replay_index(self.web_replay_dir) if self.web_replay_dir else None
        self._web_tls: dict[str, dict[str, bytes]] = {}
        candidates = [lock_path, self.mirror_dir / LOCK_NAME, os.environ.get("D153_MIRROR_LOCK")]
        found = next((Path(c) for c in candidates if c and Path(c).is_file()), None)
        if found is None:
            raise MirrorError(f"no {LOCK_NAME} for {self.mirror_dir}")
        self.lock_path = found
        raw = found.read_bytes()
        self.lock_sha256 = hashlib.sha256(raw).hexdigest()
        self.lock = check_lock(json.loads(raw))
        # The Judge's /tmp can be memory backed: D153_MIRROR_WORK names a disk directory.
        base = work_dir or os.environ.get("D153_MIRROR_WORK")
        self.work_dir = Path(base) if base else Path(tempfile.mkdtemp(prefix="d153-pymirror-"))
        self.work_dir.mkdir(parents=True, exist_ok=True)
        self.tls_hosts = sorted({urlsplit(u).hostname for u in self.lock["ghraw"]})
        self._tls: dict[str, bytes] | None = None
        self._guard = threading.Lock()
        self._building: dict[str, threading.Lock] = {}
        self._checked: dict[str, tuple[int, int]] = {}
        self._made: set[str] = set()  # archives this object built (its lock, its certificate)

    # Facts from the lock.
    def instance(self, instance_id: str) -> dict:
        try:
            return self.lock["instances"][instance_id]
        except KeyError:
            raise MirrorError(f"{instance_id}: not in the verify mirror lock") from None

    def files_for(self, instance_id: str) -> list[str]:
        """The instance's own files plus, when it runs the verifier's
        parser, the shared parser closure."""
        entry = self.instance(instance_id)
        names = set(entry.get("files", []))
        if entry.get("parser"):
            names |= set((self.lock.get("parser") or {}).get("files", []))
        return sorted(names)

    def needs_tls(self, instance_id: str) -> bool:
        return bool(self.instance(instance_id).get("ghraw"))

    def web_replay_for(self, instance_id: str) -> dict | None:
        """The instance's web replay index entry, or None (also for a mirror
        made without ``web_replay_dir``, as every Judge mirror is)."""
        if self.web_replay is None:
            return None
        self.instance(instance_id)  # refuses an instance that is not in the lock
        return self.web_replay["instances"].get(instance_id)

    def web_tls(self, instance_id: str) -> dict[str, bytes]:
        """A throwaway CA and a leaf for the instance's recorded HTTPS hosts
        (made once per process and instance)."""
        entry = self.web_replay_for(instance_id)
        if entry is None:
            raise MirrorError(f"{instance_id}: no recorded web replay")
        with self._guard:
            if instance_id not in self._web_tls:
                hosts = sorted({t.rsplit(":", 1)[0] for t in entry["tunnels"]}) or ["d153-web-replay.invalid"]
                self._web_tls[instance_id] = make_tls(hosts, label="web replay")
            return self._web_tls[instance_id]

    def _web_source(self, name: str, sha256: str, size: int) -> Path:
        path = self.web_replay_dir / name
        try:
            stat = path.stat()
        except FileNotFoundError:
            raise MirrorError(f"web replay file missing: {name}") from None
        if stat.st_size != size or sha256_file(path) != sha256:
            raise MirrorError(f"web replay file does not match its index: {name}")
        return path

    def web_members(self, instance_id: str) -> list[tuple[str, bytes | Path, int]]:
        """``webreplay/``: the server, the instance's recording and the TLS
        material (empty for an instance without a recorded web replay)."""
        entry = self.web_replay_for(instance_id)
        if entry is None:
            return []
        recording = self._web_source(entry["file"], entry["sha256"], entry["size"])
        check_web_replay(json.loads(recording.read_bytes()), instance_id)
        daemon = self.web_replay_dir / WEB_REPLAY_DAEMON
        if not daemon.is_file():
            raise MirrorError(f"web replay server missing: {daemon}")
        tls = self.web_tls(instance_id)
        sub = WEB_REPLAY_SUBDIR
        return [(f"{sub}/{WEB_REPLAY_DAEMON}", daemon, 0o644), (f"{sub}/exchanges.json", recording, 0o644),
                (f"{sub}/tls/ca.pem", tls["ca.pem"], 0o644), (f"{sub}/tls/leaf.pem", tls["leaf.pem"], 0o644),
                (f"{sub}/tls/leaf.key", tls["leaf.key"], 0o600)]

    def tls(self) -> dict[str, bytes]:
        with self._guard:
            if self._tls is None:
                self._tls = make_tls(self.tls_hosts)
            return self._tls

    # Files.
    def _source(self, rel: str, sha256: str, size: int) -> Path:
        path = self.mirror_dir / rel
        try:
            stat = path.stat()
        except FileNotFoundError:
            raise MirrorError(f"mirror file missing: {rel}") from None
        key = str(path)
        if self._checked.get(key) != (stat.st_size, stat.st_mtime_ns):
            if stat.st_size != size or sha256_file(path) != sha256:
                raise MirrorError(f"mirror file does not match the lock: {rel}")
            self._checked[key] = (stat.st_size, stat.st_mtime_ns)
        return path

    def members(self, instance_id: str) -> list[tuple[str, bytes | Path, int]]:
        """(archive path, content or source file, mode) of an instance's archive."""
        entry = self.instance(instance_id)
        files = self.lock["files"]
        out: list[tuple[str, bytes | Path, int]] = []
        projects: dict[str, list[tuple[str, dict]]] = {}
        for name in self.files_for(instance_id):
            item = files[name]
            out.append((f"files/{name}", self._source(f"files/{name}", item["sha256"], item["size"]), 0o644))
            projects.setdefault(normalize(item["project"]), []).append((name, item))
        # Pages read without any download (pip's version check, a page uv's
        # resolution looks at): listed, their files are not in the mirror.
        for project, item in sorted((self.lock.get("index_only") or {}).items()):
            if project not in projects:
                projects[project] = [(f["filename"], f) for f in item["files"]]
        out.append(("simple/index.html", root_page(list(projects)), 0o644))
        for project, entries in sorted(projects.items()):
            out.append((f"simple/{project}/index.html", simple_page(project, entries), 0o644))
        ghraw = sorted(set(entry.get("ghraw", [])))
        if ghraw:
            index = {}
            for url in ghraw:
                item = self.lock["ghraw"][url]
                rel = ghraw_relpath(url)
                out.append((f"ghraw/{rel}", self._source(f"ghraw/{rel}", item["sha256"], item["size"]), 0o644))
                index[normalize_url(url)] = {"status": item["status"], "content_type": item.get("content_type"),
                                             "file": rel}
            out.append(("ghraw/index.json", json.dumps(index, indent=1, sort_keys=True).encode() + b"\n", 0o644))
            tls = self.tls()
            out += [("tls/ca.pem", tls["ca.pem"], 0o644), ("tls/leaf.pem", tls["leaf.pem"], 0o644),
                    ("tls/leaf.key", tls["leaf.key"], 0o600)]
        for rel in sorted(set(entry.get("python", []))):
            item = self.lock["python_downloads"][rel]
            out.append((f"python/{rel}", self._source(f"python/{rel}", item["sha256"], item["size"]), 0o644))
        out += self.web_members(instance_id)
        return out

    def archive_for(self, instance_id: str) -> Path:
        """An uncompressed tar of the instance's mirror, members relative to
        the server root (the backend unpacks it at ``REMOTE_ROOT``)."""
        _CURRENT.set(instance_id)
        with self._guard:
            building = self._building.setdefault(instance_id, threading.Lock())
        with building:
            # A web replay archive has its own name: a Judge process sharing
            # the work directory never picks it up.
            suffix = ".webreplay.tar" if self.web_replay_for(instance_id) is not None else ".tar"
            target = self.work_dir / f"{instance_id}{suffix}"
            if instance_id in self._made and target.exists():
                os.utime(target)
                return target
            members = self.members(instance_id)
            manifest: dict[str, str] = {}
            tmp = target.with_name(f"{target.name}.{secrets.token_hex(4)}.tmp")
            dirs: set[str] = set()
            with tarfile.open(tmp, "w", format=tarfile.PAX_FORMAT) as archive:
                for name, source, mode in members:
                    parent = name.rsplit("/", 1)[0] if "/" in name else ""
                    chain = []
                    while parent and parent not in dirs:
                        chain.append(parent)
                        dirs.add(parent)
                        parent = parent.rsplit("/", 1)[0] if "/" in parent else ""
                    for directory in reversed(chain):
                        info = self._info(directory, 0, 0o755)
                        info.type = tarfile.DIRTYPE
                        archive.addfile(info)
                    if isinstance(source, Path):
                        size = source.stat().st_size
                        with open(source, "rb") as stream:
                            digest = hashlib.sha256()
                            archive.addfile(self._info(name, size, mode), _Hashing(stream, digest))
                        manifest[name] = digest.hexdigest()
                    else:
                        archive.addfile(self._info(name, len(source), mode), io.BytesIO(source))
                        manifest[name] = hashlib.sha256(source).hexdigest()
                summary = {"format": FORMAT, "instance": instance_id, "lock_sha256": self.lock_sha256,
                           "cutoff": self.lock["cutoff"], "files": manifest}
                web = self.web_replay_for(instance_id)
                if web is not None:
                    summary["web_replay"] = {"file": web["file"], "sha256": web["sha256"]}
                data = json.dumps(summary, indent=1, sort_keys=True).encode() + b"\n"
                archive.addfile(self._info("manifest.json", len(data), 0o644), io.BytesIO(data))
            os.replace(tmp, target)
            self._made.add(instance_id)
            self._prune(keep=target)
            return target

    @staticmethod
    def _info(name: str, size: int, mode: int) -> tarfile.TarInfo:
        info = tarfile.TarInfo(name)
        info.size, info.mode, info.mtime = size, mode, ARCHIVE_MTIME
        info.uid = info.gid = 0
        info.uname = info.gname = "root"
        return info

    def _prune(self, keep: Path) -> None:
        # Several shard processes may share D153_MIRROR_WORK and prune at the
        # same time: an archive that vanishes between the listing and its
        # stat is simply gone, never an error of this build.
        archives = []
        for path in self.work_dir.glob("*.tar"):
            try:
                archives.append((path.stat().st_mtime, path))
            except OSError:
                continue
        archives.sort(key=lambda item: item[0], reverse=True)
        cutoff = time.time() - PRUNE_AFTER_SEC
        for mtime, path in archives[MAX_CACHED:]:
            if path != keep and mtime < cutoff:
                try:
                    path.unlink()
                except OSError:
                    pass

    def verify_env(self, port: int = DEFAULT_PORT, instance_id: str | None = None,
                   root: str = REMOTE_ROOT, network: str = "none") -> dict[str, str]:
        return verify_env(port, instance_id, root=root, mirror=self, network=network)

    def services(self, port: int = DEFAULT_PORT, instance_id: str | None = None,
                 root: str = REMOTE_ROOT, network: str = "none") -> list[dict]:
        return services_for(port, instance_id, root=root, mirror=self, network=network)


class _Hashing:
    """A read only stream that hashes what tarfile copies out of it."""

    def __init__(self, stream, digest) -> None:
        self.stream, self.digest = stream, digest

    def read(self, size: int = -1) -> bytes:
        data = self.stream.read(size)
        self.digest.update(data)
        return data


# == module level interface I4 ==

_MIRRORS: dict[tuple[str, str], Mirror] = {}
_MIRRORS_LOCK = threading.Lock()


def configure(mirror_dir: str | os.PathLike, lock_path: str | os.PathLike | None = None,
              work_dir: str | os.PathLike | None = None,
              web_replay_dir: str | os.PathLike | None = None) -> Mirror:
    """The process wide Mirror for ``mirror_dir`` (and ``web_replay_dir``),
    made once."""
    key = (str(Path(mirror_dir).resolve()), str(lock_path or "")) + (
        (str(Path(web_replay_dir).resolve()),) if web_replay_dir else ())
    with _MIRRORS_LOCK:
        mirror = _MIRRORS.get(key)
        if mirror is None:
            mirror = _MIRRORS[key] = Mirror(mirror_dir, lock_path, work_dir, web_replay_dir)
            _MIRRORS[("", "")] = mirror
        return mirror


def _default(mirror_dir=None, lock_path=None, web_replay_dir=None) -> Mirror | None:
    if mirror_dir:
        return configure(mirror_dir, lock_path, web_replay_dir=web_replay_dir)
    if web_replay_dir:
        raise MirrorError("a web replay needs the mirror directory it extends (pass mirror_dir)")
    with _MIRRORS_LOCK:
        mirror = _MIRRORS.get(("", ""))
    if mirror is None and os.environ.get("D153_MIRROR_DIR"):
        mirror = configure(os.environ["D153_MIRROR_DIR"], lock_path)
    return mirror


def archive_for(instance_id: str, mirror_dir: str | os.PathLike | None = None,
                lock_path: str | os.PathLike | None = None,
                web_replay_dir: str | os.PathLike | None = None) -> Path:
    """I4: the per instance mirror archive (uncompressed tar); with
    ``web_replay_dir`` (Work's dev verify) it includes the instance's
    recorded web replay when the replay index lists the instance."""
    mirror = _default(mirror_dir, lock_path, web_replay_dir)
    if mirror is None:
        raise MirrorError("no mirror directory (pass mirror_dir or set D153_MIRROR_DIR)")
    return mirror.archive_for(instance_id)


def verify_env(port: int = DEFAULT_PORT, instance_id: str | None = None, *, root: str = REMOTE_ROOT,
               mirror_dir: str | os.PathLike | None = None, mirror: Mirror | None = None,
               network: str = "none", web_replay_dir: str | os.PathLike | None = None) -> dict[str, str]:
    """I4: the variables added to the verify process only.

    ``instance_id`` defaults to the instance of the last ``archive_for``
    call in the same task or thread (a context variable), so a caller that
    asks for the archive and then for the environment in one coroutine gets
    the instance's GitHub raw settings without naming it twice. A caller
    should pass it: the context variable does not cross ``to_thread`` (the
    worker runs in a copy of the caller's context), which is how the
    backend builds the archive.

    ``network`` is the verify sandbox's network, never taken from a
    context variable; the backend passes it for every verify sandbox. With
    ``public`` the GitHub raw proxy and CA variables are left out: the
    verifier fetches the commit addressed files from the host itself, as
    the reference does, and the tests that need the internet (the reason
    the instance has a public verify) reach it without a proxy that would
    refuse them. With ``none`` they are set for a GitHub raw instance.

    With a web replay (``web_replay_dir``, or a mirror made with it) and an
    instance in its index, an offline verify routes every non loopback
    HTTP and HTTPS request to the replay server (``web_replay_env`` on
    ``web_replay_port(port)``); those settings replace the GitHub raw ones,
    whose responses the recording holds. A public verify gets neither.

    Fails closed: a named instance with no mirror to look it up in, or a
    network other than ``none`` and ``public``, raises ``MirrorError``
    instead of silently choosing the GitHub raw settings.
    """
    if network not in NETWORKS:
        raise MirrorError(f"verify network {network!r} is not one of {NETWORKS}")
    index = f"http://127.0.0.1:{int(port)}/simple"
    env = {
        "PIP_INDEX_URL": index,
        "UV_DEFAULT_INDEX": index,
        "UV_PYTHON_INSTALL_MIRROR": f"http://127.0.0.1:{int(port)}/python",
    }
    instance_id = instance_id or _CURRENT.get()
    mirror = mirror or _default(mirror_dir, web_replay_dir=web_replay_dir)
    if instance_id and mirror is None:
        raise MirrorError(f"{instance_id}: no verify mirror (pass mirror_dir, call archive_for first "
                          "or set D153_MIRROR_DIR)")
    if web_replay_dir and (mirror.web_replay_dir is None
                           or mirror.web_replay_dir.resolve() != Path(web_replay_dir).resolve()):
        raise MirrorError(f"the mirror for {instance_id} was made without the web replay {web_replay_dir}")
    if instance_id and network == "none" and mirror.web_replay_for(instance_id) is not None:
        env.update(web_replay_env(web_replay_port(port), f"{root}/{WEB_REPLAY_SUBDIR}/tls/ca.pem"))
        return env
    # needs_tls also refuses an instance that is not in the lock.
    if instance_id and mirror.needs_tls(instance_id) and network != "public":
        proxy = f"http://127.0.0.1:{int(port)}"
        env.update({
            "HTTPS_PROXY": proxy,
            "https_proxy": proxy,
            "NO_PROXY": LOOPBACK_NO_PROXY,
            "no_proxy": LOOPBACK_NO_PROXY,
            "REQUESTS_CA_BUNDLE": f"{root}/tls/ca.pem",
        })
    return env


def services_for(port: int = DEFAULT_PORT, instance_id: str | None = None, *, root: str = REMOTE_ROOT,
                 mirror_dir: str | os.PathLike | None = None, mirror: Mirror | None = None,
                 network: str = "none", web_replay_dir: str | os.PathLike | None = None) -> list[dict]:
    """The in sandbox servers a verify sandbox needs besides ``pymirrord``:
    the web replay server for an instance with a recorded web replay in an
    offline verify, else none. Each item names the server, its argv, its
    loopback port and the path that answers 200 once it serves."""
    if network not in NETWORKS:
        raise MirrorError(f"verify network {network!r} is not one of {NETWORKS}")
    instance_id = instance_id or _CURRENT.get()
    mirror = mirror or _default(mirror_dir, web_replay_dir=web_replay_dir)
    if not instance_id or mirror is None or network != "none" or mirror.web_replay_for(instance_id) is None:
        return []
    web = web_replay_port(port)
    base = f"{root}/{WEB_REPLAY_SUBDIR}"
    return [{"name": "webreplayd", "port": web, "ready_path": WEB_REPLAY_READY,
             "argv": [SANDBOX_PYTHON, "-I", "-S", f"{base}/{WEB_REPLAY_DAEMON}", "serve", "--root", base,
                      "--port", str(web)]}]


def daemon_path() -> Path:
    """The in sandbox server (the backend copies it to ``REMOTE_DAEMON``)."""
    return Path(__file__).with_name("pymirrord.py")


def server_argv(port: int = DEFAULT_PORT, root: str = REMOTE_ROOT, script: str = REMOTE_DAEMON,
                python: str = SANDBOX_PYTHON) -> list[str]:
    return [python, "-I", "-S", script, "--root", root, "--port", str(int(port))]
