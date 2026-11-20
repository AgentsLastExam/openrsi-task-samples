"""T3 relay transparency on the live path (DESIGN_v3 5.7; standard library only).

Two comparisons, both exchange by exchange.

Within the relayed run (trial ``a-t3``, OpenHands in a network none sandbox
reaching the shard's proxy only through relayd and the Judge side channel):
what OpenHands' httpx sent and received, recorded inside the sandbox
(``census/http-<pid>.jsonl``), against what the channel posted to the
proxy and what the proxy answered (``relay-http.jsonl``). Request line,
every header line in order, body bytes, status, the response header lines
OpenHands got (relayd sets ``Content-Length``, which the comparison takes
from the proxy's answer the same way) and body bytes must be equal, with no
renaming at all.

Against the direct run, the recorded fixture: OpenHands SDK 1.17.0 talking
to the NeMo Evaluator adapter proxy on loopback inside its sandbox, with
the stub behind it (``fixtures/openhands``), the same stub script and seed:

* upstream (what the proxy sent to the model and the model's answers):
  request bodies, statuses and response bodies;
* client (what OpenHands sent and got back): method, path, header names and
  values, request bodies, statuses, response header names and bodies. The
  relayed client side is what the channel posted to the proxy and what the
  proxy answered (the channel checks every request body's length and sha256
  against relayd's frame, and relayd sets only ``Content-Length``).

Opaque values are renamed by first appearance before bytes are compared:
tool call ids (``chatcmpl-tool-<16 hex>``), response ids (``chatcmpl-<16
hex>`` from the stub's generator, or ``chatcmpl-<X-Request-Id>`` once the
ledger tag supplies the request id, as vLLM does), session ids in paths and
the ``created`` second, and the wall clock line OpenHands writes into its own
system message (the recipe's ``system_message`` interceptor replaces that
message upstream). Header values allowed to differ, each for a stated
reason, are listed in ``ALLOWED_HEADER_VALUES``. The recording installed
OpenHands with an earlier pin list (openai 2.46.0, litellm 1.93.0), the
offline layer installs the committed lock at the cutoff (openai 2.16.0,
litellm 1.83.0); when the client library (``X-Stainless-Package-Version``)
differs, header order and the client's own header values are not
comparable between the runs and are reported, not judged: the within run
comparison judges them.
"""

from __future__ import annotations

import base64
import json
import lzma
import re
from pathlib import Path

TOOL_ID = re.compile(rb"chatcmpl-tool-[0-9a-f]{16}")
RESPONSE_ID = re.compile(rb"chatcmpl-(?!tool-)[0-9a-f]{16}(?:\.[0-9]{6}\.[0-9a-f]{8})?")
CREATED = re.compile(rb'"created":[0-9]+')
DATETIME = re.compile(rb"The current date and time is: [0-9T:.\-]+")
SESSION = re.compile(r"/s/[0-9a-f]+(?=/|$)")
ALLOWED_HEADER_VALUES = {
    "host": "the proxy listens on another port in each run",
    "content-length": "the renamed ids have other lengths",
    "x-stainless-runtime-version": "the recording's agent sandbox fetched CPython 3.13.16 online (a recording "
                                   "deviation); the offline layer installs 3.13.14, the release at the cutoff",
    "date": "wall clock",
    "authorization": "each run's placeholder key (the recording's, and configgen's fixed placeholder)",
}
# Header names the relayed upstream request carries in addition: the ledger
# tag's request id (DESIGN_v3 4.3).
ADDED_UPSTREAM_HEADERS = ("x-request-id",)


class Canon:
    """Renames opaque ids by first appearance, one table per id kind."""

    def __init__(self) -> None:
        self.tables: dict[bytes, dict[bytes, int]] = {}

    def _sub(self, pattern: re.Pattern, label: bytes, data: bytes) -> bytes:
        table = self.tables.setdefault(label, {})

        def rename(match: re.Match) -> bytes:
            number = table.setdefault(match.group(0), len(table) + 1)
            return label + b"#%d" % number

        return pattern.sub(rename, data)

    def body(self, data: bytes) -> bytes:
        data = self._sub(TOOL_ID, b"chatcmpl-tool-", data)
        data = self._sub(RESPONSE_ID, b"chatcmpl-", data)
        data = DATETIME.sub(b"The current date and time is: <now>", data)
        return CREATED.sub(b'"created":0', data)


def read_xz(path: Path) -> list[dict]:
    return [json.loads(line) for line in lzma.decompress(path.read_bytes()).decode().splitlines() if line]


def read_jsonl(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def _b64(value: str) -> bytes:
    return base64.b64decode(value)


def _pairs_from_lines(lines: list[str]) -> list[list[str]]:
    pairs = []
    for line in lines:
        name, _, value = line.partition(":")
        pairs.append([name, value.strip()])
    return pairs


def client_records_from_relay(rows: list[dict]) -> list[dict]:
    """The channel's proxy exchanges in the fixture's record shape."""
    out = []
    for row in rows:
        out.append({"method": row["method"], "path": row["target"], "headers": _pairs_from_lines(row["headers"]),
                    "body_b64": row["body_b64"],
                    "response": {"status": int(row["response"]["status"].split()[1]),
                                 "headers": _pairs_from_lines(row["response"]["framed_headers"]),
                                 "body_b64": row["response"]["body_b64"]}})
    return out


def _first_difference(a: bytes, b: bytes) -> dict:
    index = next((i for i, (x, y) in enumerate(zip(a, b, strict=False)) if x != y), min(len(a), len(b)))
    return {"offset": index, "direct": a[max(0, index - 60):index + 60].decode("utf-8", "replace"),
            "relayed": b[max(0, index - 60):index + 60].decode("utf-8", "replace"),
            "lengths": [len(a), len(b)]}


def _headers_check(direct: list, relayed: list, *, added=()) -> list[str]:
    """Problems: header names in order (case kept) must be equal, values
    equal except the allowed ones."""
    problems = []
    relayed = [h for h in relayed if h[0].lower() not in added]
    if [h[0] for h in direct] != [h[0] for h in relayed]:
        problems.append(f"names {[h[0] for h in direct]} != {[h[0] for h in relayed]}")
        return problems
    for (name, a), (_, b) in zip(direct, relayed, strict=True):
        if a != b and name.lower() not in ALLOWED_HEADER_VALUES:
            problems.append(f"{name}: {a!r} != {b!r}")
    return problems


def client_library(records: list[dict]) -> str | None:
    for record in records[:1]:
        for name, value in record["headers"]:
            if name.lower() == "x-stainless-package-version":
                return value
    return None


def compare(direct: list[dict], relayed: list[dict], *, side: str) -> dict:
    """Exchange by exchange comparison; ``side`` is ``upstream`` or ``client``."""
    canon_d, canon_r = Canon(), Canon()
    libraries = [client_library(direct), client_library(relayed)]
    headers_comparable = libraries[0] == libraries[1]
    report = {"side": side, "direct": len(direct), "relayed": len(relayed), "compared": 0,
              "request_bodies_equal": 0, "statuses_equal": 0, "response_bodies_equal": 0,
              "headers_equal": 0, "response_header_names_equal": 0, "paths_equal": 0,
              "client_library": libraries, "headers_comparable": headers_comparable,
              "header_differences_by_library": [], "allowed_header_differences": {}, "mismatches": []}
    for index, (d, r) in enumerate(zip(direct, relayed, strict=False)):
        report["compared"] += 1
        problems = []
        body_d, body_r = canon_d.body(_b64(d["body_b64"])), canon_r.body(_b64(r["body_b64"]))
        if body_d == body_r:
            report["request_bodies_equal"] += 1
        else:
            problems.append({"request_body": _first_difference(body_d, body_r)})
        if d["response"]["status"] == r["response"]["status"]:
            report["statuses_equal"] += 1
        else:
            problems.append({"status": [d["response"]["status"], r["response"]["status"]]})
        resp_d = canon_d.body(_b64(d["response"]["body_b64"]))
        resp_r = canon_r.body(_b64(r["response"]["body_b64"]))
        if resp_d == resp_r:
            report["response_bodies_equal"] += 1
        else:
            problems.append({"response_body": _first_difference(resp_d, resp_r)})
        added = ADDED_UPSTREAM_HEADERS if side == "upstream" else ()
        header_problems = _headers_check(d["headers"], r["headers"], added=added)
        if header_problems and not headers_comparable:
            if header_problems not in report["header_differences_by_library"]:
                report["header_differences_by_library"].append(header_problems)
            report["headers_equal"] += 1
        elif header_problems:
            problems.append({"request_headers": header_problems})
        else:
            report["headers_equal"] += 1
            kept = [h for h in r["headers"] if h[0].lower() not in added]
            for (name, a), (_, b) in zip(d["headers"], kept, strict=True):
                if a != b:
                    key = name.lower()
                    report["allowed_header_differences"][key] = report["allowed_header_differences"].get(key, 0) + 1
        if side == "client":
            if SESSION.sub("/s/SID", d["path"]) == SESSION.sub("/s/SID", r["path"]) and d["method"] == r["method"]:
                report["paths_equal"] += 1
            else:
                problems.append({"path": [d["method"], d["path"], r["method"], r["path"]]})
            names_d = [h[0].lower() for h in d["response"]["headers"]]
            names_r = [h[0].lower() for h in r["response"]["headers"]]
            if names_d == names_r:
                report["response_header_names_equal"] += 1
            else:
                problems.append({"response_header_names": [names_d, names_r]})
        if problems and len(report["mismatches"]) < 5:
            report["mismatches"].append({"index": index, "problems": problems})
    facets = ["request_bodies_equal", "statuses_equal", "response_bodies_equal", "headers_equal"]
    if side == "client":
        facets += ["paths_equal", "response_header_names_equal"]
    report["equal"] = (len(direct) == len(relayed) and report["compared"] == len(direct)
                       and all(report[f] == report["compared"] for f in facets))
    return report


def posts(rows: list[dict]) -> list[dict]:
    return [r for r in rows if r.get("method") == "POST"]


def captured_exchanges(census: Path, sid: str | None = None) -> list[dict]:
    """The httpx exchanges recorded inside the sandbox, in time order, for
    the session's model endpoint."""
    rows = []
    for path in sorted(census.glob("http-*.jsonl")):
        rows += read_jsonl(path)
    rows.sort(key=lambda row: row["t"])
    return [row for row in rows if "/chat/completions" in row["url"]
            and (sid is None or f"/s/{sid}/" in row["url"])]


def within_run(captured: list[dict], relayed: list[dict]) -> dict:
    """Client side bytes in the sandbox against the channel's proxy
    exchanges of the same run: no renaming, every byte."""
    report = {"captured": len(captured), "relayed": len(relayed), "compared": 0, "requests_equal": 0,
              "responses_equal": 0, "mismatches": []}
    for index, (c, r) in enumerate(zip(captured, relayed, strict=False)):
        report["compared"] += 1
        problems = []
        path = re.sub(r"^https?://[^/]+", "", c["url"])
        request_c = [c["method"], path, c["headers"], c["body_b64"]]
        request_r = [r["method"], r["target"], _pairs_from_lines(r["headers"]), r["body_b64"]]
        if request_c == request_r:
            report["requests_equal"] += 1
        else:
            problems.append({"request": [x != y for x, y in zip(request_c, request_r, strict=True)],
                             "headers": [c["headers"], _pairs_from_lines(r["headers"])][:2]
                             if request_c[2] != request_r[2] else None})
        response = c.get("response") or {}
        response_r = [int(r["response"]["status"].split()[1]), _pairs_from_lines(r["response"]["framed_headers"]),
                      r["response"]["body_b64"]]
        response_c = [response.get("status"), response.get("headers"), response.get("body_b64")]
        if response_c == response_r:
            report["responses_equal"] += 1
        else:
            problems.append({"response": [x != y for x, y in zip(response_c, response_r, strict=True)],
                             "headers": [response_c[1], response_r[1]] if response_c[1] != response_r[1] else None,
                             "error": c.get("error")})
        if problems and len(report["mismatches"]) < 5:
            report["mismatches"].append({"index": index, "problems": problems})
    report["equal"] = (len(captured) == len(relayed) > 0 and report["requests_equal"] == len(captured)
                       and report["responses_equal"] == len(captured))
    return report


def t3_report(fixtures: Path, trial_out: Path, sid: str | None = None) -> dict:
    """The a-t3 trial: within the run, and both sides against ``fixtures/openhands``."""
    relay_rows = read_jsonl(trial_out / "relay-http.jsonl")
    inside = within_run(captured_exchanges(trial_out / "census", sid), relay_rows)
    upstream = compare(posts(read_xz(fixtures / "openhands" / "upstream.jsonl.xz")),
                       posts(read_jsonl(trial_out / "upstream.jsonl")), side="upstream")
    client = compare(read_xz(fixtures / "openhands" / "client.jsonl.xz"),
                     client_records_from_relay(relay_rows), side="client")
    return {"within_run": inside, "upstream": upstream, "client": client,
            "equal": inside["equal"] and upstream["equal"] and client["equal"],
            "allowed_header_values": ALLOWED_HEADER_VALUES}
