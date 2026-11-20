"""Ed25519 receipts over canonical JSON (DV2 I10, data-policy.json receipts).

A receipt is a JSON object; its signature is Ed25519 over the canonical JSON
of the object without its sig field, written as lowercase hex, and key_id is
the first 16 hex characters of sha256 of the raw 32 byte public key. The
cryptography package is used when it is importable; otherwise a pure Python
RFC 8032 implementation signs and verifies (the Judge verifies with its own
copy in tests/integrity.py).
"""
from __future__ import annotations

import hashlib
import json
import os
import stat
from pathlib import Path


def canonical_json(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def receipt_message(receipt):
    return canonical_json({k: v for k, v in receipt.items() if k != "sig"}).encode("utf-8")


def key_id(public_key):
    return hashlib.sha256(public_key).hexdigest()[:16]


# Pure Python RFC 8032 (extended twisted Edwards coordinates).

_P = 2 ** 255 - 19
_L = 2 ** 252 + 27742317777372353535851937790883648493
_D = -121665 * pow(121666, _P - 2, _P) % _P
_I = pow(2, (_P - 1) // 4, _P)


def _xrecover(y, sign):
    xx = (y * y - 1) * pow(_D * y * y + 1, _P - 2, _P) % _P
    x = pow(xx, (_P + 3) // 8, _P)
    if (x * x - xx) % _P:
        x = x * _I % _P
    if (x * x - xx) % _P:
        return None
    if x == 0 and sign:
        return None
    if x & 1 != sign:
        x = _P - x
    return x


def _add(a, b):
    x1, y1, z1, t1 = a
    x2, y2, z2, t2 = b
    pa = (y1 - x1) * (y2 - x2) % _P
    pb = (y1 + x1) * (y2 + x2) % _P
    pc = t1 * 2 * _D * t2 % _P
    pd = z1 * 2 * z2 % _P
    e, f, g, h = pb - pa, pd - pc, pd + pc, pb + pa
    return (e * f % _P, g * h % _P, f * g % _P, e * h % _P)


def _mul(s, point):
    q = (0, 1, 1, 0)
    while s:
        if s & 1:
            q = _add(q, point)
        point = _add(point, point)
        s >>= 1
    return q


def _encode(point):
    x, y, z, _ = point
    zi = pow(z, _P - 2, _P)
    x, y = x * zi % _P, y * zi % _P
    return (y | ((x & 1) << 255)).to_bytes(32, "little")


def _decode(raw):
    y = int.from_bytes(raw, "little")
    sign = y >> 255
    y &= (1 << 255) - 1
    if y >= _P:
        return None
    x = _xrecover(y, sign)
    return None if x is None else (x, y, 1, x * y % _P)


_BY = 4 * pow(5, _P - 2, _P) % _P
_BX = _xrecover(_BY, 0)
_B = (_BX, _BY, 1, _BX * _BY % _P)


def _expand(seed):
    h = hashlib.sha512(seed).digest()
    a = int.from_bytes(h[:32], "little")
    a &= (1 << 254) - 8
    a |= 1 << 254
    return a, h[32:]


def pure_public_key(seed):
    return _encode(_mul(_expand(seed)[0], _B))


def pure_sign(seed, message, public=None):
    a, prefix = _expand(seed)
    public = public or _encode(_mul(a, _B))
    r = int.from_bytes(hashlib.sha512(prefix + message).digest(), "little") % _L
    big_r = _encode(_mul(r, _B))
    k = int.from_bytes(hashlib.sha512(big_r + public + message).digest(), "little") % _L
    return big_r + ((r + k * a) % _L).to_bytes(32, "little")


def pure_verify(public_key, message, signature):
    if len(public_key) != 32 or len(signature) != 64:
        return False
    a = _decode(public_key)
    r = _decode(signature[:32])
    s = int.from_bytes(signature[32:], "little")
    if a is None or r is None or s >= _L:
        return False
    h = int.from_bytes(hashlib.sha512(signature[:32] + public_key + message).digest(), "little") % _L
    left = _mul(s, _B)
    right = _add(r, _mul(h, a))
    return (left[0] * right[2] - right[0] * left[2]) % _P == 0 and (left[1] * right[2] - right[1] * left[2]) % _P == 0


def verify(public_key, message, signature):
    try:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    except ImportError:
        return pure_verify(public_key, message, signature)
    try:
        Ed25519PublicKey.from_public_bytes(public_key).verify(signature, message)
        return True
    except (InvalidSignature, ValueError):
        return False


class Signer:
    """Holds the 32 byte seed; signs receipts."""

    def __init__(self, seed, *, prefer_library=True):
        if len(seed) != 32:
            raise ValueError("an Ed25519 seed is 32 bytes")
        self._seed = bytes(seed)
        self._library = None
        if prefer_library:
            try:
                from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
                from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
            except ImportError:
                pass
            else:
                self._library = Ed25519PrivateKey.from_private_bytes(self._seed)
                self.public_key = self._library.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
        if self._library is None:
            self.public_key = pure_public_key(self._seed)
        self.key_id = key_id(self.public_key)

    def sign(self, message):
        if self._library is not None:
            return self._library.sign(message)
        return pure_sign(self._seed, message, self.public_key)

    def receipt(self, fields):
        """fields plus key_id and sig; any key_id or sig in fields is replaced."""
        receipt = {k: v for k, v in fields.items() if k not in ("sig", "key_id")}
        receipt["key_id"] = self.key_id
        receipt["sig"] = self.sign(receipt_message(receipt)).hex()
        return receipt


def generate_key_file(path):
    """Write a new random seed as 64 hex characters with mode 0600; returns the Signer."""
    path = Path(path)
    seed = os.urandom(32)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as stream:
        stream.write(seed.hex() + "\n")
    return Signer(seed)


def load_signer(path):
    path = Path(path)
    mode = path.stat().st_mode
    if mode & (stat.S_IRWXG | stat.S_IRWXO):
        raise PermissionError(f"the signing key file must not be readable by group or others (mode {oct(mode & 0o777)})")
    text = path.read_text().strip()
    try:
        seed = bytes.fromhex(text)
    except ValueError:
        raise ValueError("the signing key file holds 64 hex characters (a 32 byte Ed25519 seed)") from None
    return Signer(seed)


def verify_receipt_signature(receipt, public_key):
    """Signature and key id of one receipt (no policy rules; the Judge applies those)."""
    try:
        signature = bytes.fromhex(receipt["sig"])
    except (KeyError, TypeError, ValueError):
        return False
    return receipt.get("key_id") == key_id(public_key) and verify(public_key, receipt_message(receipt), signature)
