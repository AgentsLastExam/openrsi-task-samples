"""Request rules of the environment route: structured requests only, never free text.

Three request bodies exist, each a JSON object with exactly these keys:

    generate   {"parent": ENV_ID, "direction": "harder" | "simpler"}
    revise     {"direction": "harder" | "simpler"}           (the chain id is in the path)
    build      {"receipt": RECEIPT_ID}  or  {"receipt": RECEIPT_ID, "task": TASK_NAME}

ENV_ID is an environment id this route minted (``env-<10 digits>-<12 hex>``),
RECEIPT_ID a receipt id of the data policy's pattern, TASK_NAME the name of
one task directory inside a receipted archive of many tasks (letters,
digits, dot, underscore and hyphen; the route checks that the archive has
it). Any other key, a missing key, a value of another type or shape, a
duplicated key, a body that is not UTF-8 JSON or a body over 4096 bytes is
refused, so the research agent's own words never become task text.

The egress gateway (``egress_gateway/envroute.py``) and the Work client
(``environment/tools/envroute.py``) apply the same rules with their own copy;
``setup/tests/test_envroute.py`` checks that the three copies agree.
"""
from __future__ import annotations

import json
import re

MAX_BODY = 4096
DIRECTIONS = ("harder", "simpler")
RECEIPT_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{7,127}$")
ENV_ID = re.compile(r"^env-[0-9]{10}-[0-9a-f]{12}$")
CHAIN_ID = re.compile(r"^chn-[0-9]{10}-[0-9a-f]{12}$")
TASK_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
KINDS = {
    "generate": ({"parent", "direction"}, set()),
    "revise": ({"direction"}, set()),
    "build": ({"receipt"}, {"task"}),
}


class RequestRefused(ValueError):
    """A request the route refuses; ``code`` is a short stable reason."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


def _no_duplicates(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise RequestRefused("duplicate_key", "a key appears twice in the request")
        out[key] = value
    return out


def parse_body(raw):
    """The JSON object of a request body (bytes), or RequestRefused."""
    if not isinstance(raw, (bytes, bytearray)) or len(raw) > MAX_BODY:
        raise RequestRefused("body_size", f"the request body is at most {MAX_BODY} bytes")
    try:
        obj = json.loads(bytes(raw).decode("utf-8"), object_pairs_hook=_no_duplicates)
    except RequestRefused:
        raise
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise RequestRefused("body_json", "the request body is one UTF-8 JSON object") from None
    if not isinstance(obj, dict):
        raise RequestRefused("body_json", "the request body is one UTF-8 JSON object")
    return obj


def check(kind, obj):
    """The request of this kind with its exact keys and value shapes, or RequestRefused."""
    required, optional = KINDS[kind]
    if not isinstance(obj, dict):
        raise RequestRefused("body_json", "the request body is one JSON object")
    keys = set(obj)
    if not required <= keys or keys - required - optional:
        allowed = sorted(required | optional)
        raise RequestRefused("fields", f"a {kind} request has exactly the keys {allowed} (no other field, no free text)")
    for key, value in obj.items():
        if not isinstance(value, str):
            raise RequestRefused("value", f"{key} is a string")
    if "direction" in obj and obj["direction"] not in DIRECTIONS:
        raise RequestRefused("direction", "direction is harder or simpler")
    if "parent" in obj and not ENV_ID.fullmatch(obj["parent"]):
        raise RequestRefused("parent", "parent is an environment id this route admitted (env-<digits>-<hex>)")
    if "receipt" in obj and not RECEIPT_ID.fullmatch(obj["receipt"]):
        raise RequestRefused("receipt", "receipt is a receipt id of the data policy's pattern")
    if "task" in obj and not TASK_NAME.fullmatch(obj["task"]):
        raise RequestRefused("task", "task is the name of one task directory of the receipted archive")
    return {key: obj[key] for key in sorted(obj)}


def parse(kind, raw):
    return check(kind, parse_body(raw))


def canonical(obj):
    """The bytes the gateway forwards: canonical JSON of the checked request."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")
