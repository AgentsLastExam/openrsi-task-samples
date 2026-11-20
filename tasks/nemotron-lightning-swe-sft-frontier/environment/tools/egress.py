#!/usr/bin/env python3
"""Work client of the operator egress gateway (standard library only).

Work has no network except the gateway, reached through the sandbox's
HTTPS proxy. The gateway URL is D153_GATEWAY_URL and the token
D153_GATEWAY_TOKEN (the agent's provider key variable is used when the
token variable is unset). Every byte of outside data that may become
training data must come through here or through HF_ENDPOINT on the
gateway, with its signed receipt kept under /workspace/research/receipts.

What the gateway offers (data-policy.json egress): read only discovery of
every Hugging Face dataset and model outside the benchmark deny list
(search, cards, file listings, dataset viewer previews), downloads of any
dataset at a pinned commit whose card licenses are in dataset_licenses
(rows screened, signed receipts), models at a pinned commit as selection
tools (never text generators), the current PyPI index minus benchmark
packages, and arXiv read only. GitHub stays blocked. No curated list exists:
find data yourself.

Commands:

    egress.py env
        shell lines that point huggingface_hub, pip and uv at the gateway
    egress.py pubkey
        the gateway's receipt public key and key id
    egress.py search {datasets,models} QUERY [--limit N] [--author A] [--filter F]... [--sort S]
        search the Hub (one JSON line per repository: id, downloads, likes,
        last change, licenses, task and size tags, a short description).
        QUERY matches repository ids: every space separated word must occur
        in owner/name (case insensitive), so short words find more ("swe
        trajectories", "openhands", "agent sft"); an empty QUERY lists
        everything that the other options select. --author keeps one owner,
        --filter keeps Hub tags and may repeat (license:mit,
        task_categories:text-generation, size_categories:10K<n<100K,
        format:parquet, or a plain tag such as agents), --sort orders
        descending by downloads, likes, trendingScore, createdAt or
        lastModified; --limit is at most 1000. Repositories on the benchmark
        deny list are left out. A preview (egress.py preview) is cheaper than
        a download for judging a dataset, and egress.py arxiv search finds
        the papers behind datasets.
    egress.py info REPO [--revision REV] [--repo-type dataset|model]
        repository info: the commit a revision is now, card licenses, files
    egress.py card REPO [--revision REV] [--repo-type dataset|model]
        the dataset or model card (README.md)
    egress.py preview REPO [--config C] [--split S] [--offset N] [--length N]
        rows of the dataset viewer (rows the leakage screens flag are blanked)
    egress.py fetch REPO PATH --revision COMMIT [--out DIR] [--repo-type dataset|model]
        download one file through /hf, check it against its file receipt and
        keep the receipt and row index (models: a selection tool, no rows)
    egress.py receipt REPO PATH --revision COMMIT [--file F] [--repo-type dataset|model]
        keep the receipt of a file already downloaded through HF_ENDPOINT
    egress.py arxiv search QUERY [--max N]
    egress.py arxiv get ID [--format abs|pdf|html] [--out FILE]
        read only arXiv: search the export API, fetch a paper
    egress.py sources RECEIPT_ID FILE [--samples DIR]
        manifest source entries (origin receipt) of the admissible rows of a
        fetched file; with --samples also the unchanged sample files, except
        for a row larger than the Judge's 16 MiB sample bound (its line says
        sample_too_large with the size; it can still be a transform's source)
    egress.py teachers
        the API teacher routes (kimi-k3, glm-5.3 and glm-5.3-flash), whether
        each one serves now and its budget
    egress.py teacher NAME [--request FILE]
        one chat completion on an API teacher route; keeps the exact
        response body and the teacher receipt (manifest generator.route api)
    egress.py budget NAME
        the route's token budget (and USD budget, when set), spend and remainder
    egress.py snapshot
        the signed agent route snapshot, written to
        /workspace/candidate/agent-snapshot.json and .shingles; run it after
        validate-candidate, right before rsi-submit (at most the policy's
        snapshot_max_age_sec, an hour, old when the round starts)
    egress.py verify
        check every kept receipt, row index and teacher response, and the
        receipts' age: the Judge refuses a receipt older than the policy's
        max_age_sec (120 h) at a round's start, so verify lists those already
        too old and those that turn too old within a day; ask for the
        file's receipt again (egress.py receipt) and cite the new id

The same functions are importable (Gateway, fetch, teacher_call, snapshot,
search, info, preview) for Work scripts. Teacher prompts come only from
allowlisted source rows or pinned upstream templates; text the agent writes
never goes into a sample. Only the teachers and self generation produce
training text; a transform row cites its code (path and sha256) in the
manifest.
"""
from __future__ import annotations

import argparse
import base64
import gzip
import hashlib
import json
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ElementTree
from pathlib import Path

RESEARCH = Path(os.environ.get("D153_RESEARCH_DIR", "/workspace/research"))
CANDIDATE = Path(os.environ.get("D153_CANDIDATE_DIR", "/workspace/candidate"))
DOWNLOADS = Path(os.environ.get("D153_DOWNLOAD_DIR", "/tmp/d153-hf"))
TOKEN_VARIABLES = ("D153_GATEWAY_TOKEN", "OPENAI_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY")
ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._-]{7,127}$"
POLICY = Path(__file__).resolve().parent / "data-policy.json"  # /opt/task-tools in the image
DAY = 86400
# The Judge refuses a sample file larger than 16 MiB (tests/integrity.py
# MAX_SAMPLE, code sample_size), so ``sources --samples`` writes no unchanged
# sample for such a row (readiness C4: 40 baked pool rows were larger).
SAMPLE_MAX = 16 * 1024 * 1024


def receipt_max_age():
    """The Judge's receipt age limit (data-policy.json receipts.max_age_sec; 120 h)."""
    try:
        return float(json.loads(POLICY.read_text())["receipts"]["max_age_sec"])
    except (OSError, ValueError, KeyError, TypeError):
        return 432000.0


class EgressError(Exception):
    pass


def canonical(row):
    """Row identity hash input; the same as build_assets.canonical."""
    return json.dumps(row, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)


def canonical_json(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


# Ed25519 verification (RFC 8032), so Work can check receipts as the Judge does.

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


def _decode(raw):
    y = int.from_bytes(raw, "little")
    sign = y >> 255
    y &= (1 << 255) - 1
    if y >= _P:
        return None
    x = _xrecover(y, sign)
    return None if x is None else (x, y, 1, x * y % _P)


_BY = 4 * pow(5, _P - 2, _P) % _P
_B = (_xrecover(_BY, 0), _BY, 1, _xrecover(_BY, 0) * _BY % _P)


def ed25519_verify(public_key, message, signature):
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


def verify_signature(receipt, public_key):
    try:
        signature = bytes.fromhex(receipt["sig"])
    except (KeyError, TypeError, ValueError):
        return False
    message = canonical_json({k: v for k, v in receipt.items() if k != "sig"}).encode("utf-8")
    return receipt.get("key_id") == hashlib.sha256(public_key).hexdigest()[:16] and ed25519_verify(public_key, message, signature)


def atomic_write(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


class Gateway:
    """A small client of the gateway; url and token default to the environment."""

    def __init__(self, url=None, token=None, cafile=None, timeout=1800, research=None, candidate=None):
        self.url = (url or os.environ.get("D153_GATEWAY_URL") or "").rstrip("/")
        if not self.url:
            for name in ("OPENAI_BASE_URL", "ANTHROPIC_BASE_URL"):
                value = os.environ.get(name, "")
                if "/agent" in value:
                    self.url = value.split("/agent", 1)[0].rstrip("/")
                    break
        if not self.url:
            raise EgressError("set D153_GATEWAY_URL to the gateway URL")
        self.token_variable = None if token else next((v for v in TOKEN_VARIABLES if os.environ.get(v)), None)
        self.token = token or (os.environ[self.token_variable] if self.token_variable else None)
        if not self.token:
            raise EgressError("set D153_GATEWAY_TOKEN to the gateway token")
        cafile = cafile or os.environ.get("D153_GATEWAY_CA")
        self.context = ssl.create_default_context(cafile=cafile) if cafile else ssl.create_default_context()
        self.timeout = timeout
        self.research = Path(research or RESEARCH)
        self.candidate = Path(candidate or CANDIDATE)
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler(), urllib.request.HTTPSHandler(context=self.context))
        self._pubkey = None

    def request(self, method, path, body=None, headers=None, timeout=None, ok=(200,)):
        hdrs = {"Authorization": "Bearer " + self.token, "User-Agent": "d153-egress-client/1"}
        hdrs.update(headers or {})
        req = urllib.request.Request(self.url + path, data=body, method=method, headers=hdrs)
        try:
            resp = self.opener.open(req, timeout=timeout or self.timeout)
        except urllib.error.HTTPError as exc:
            data = exc.read()
            if exc.code in ok:
                return exc.code, dict(exc.headers.items()), data
            raise EgressError(f"{method} {path.split('?')[0]}: HTTP {exc.code}: {data[:500].decode(errors='replace')}") from None
        with resp:
            return resp.status, dict(resp.headers.items()), resp.read()

    def public_key(self):
        if self._pubkey is None:
            pinned = os.environ.get("D153_RECEIPT_PUBKEY", "").strip()
            _, _, data = self.request("GET", "/receipts/pubkey")
            key = bytes.fromhex(json.loads(data)["public_key"])
            if pinned and bytes.fromhex(pinned) != key:
                raise EgressError("the gateway's key differs from D153_RECEIPT_PUBKEY")
            self._pubkey = key
        return self._pubkey

    def check(self, receipt, kind):
        if receipt.get("kind") != kind or not verify_signature(receipt, self.public_key()):
            raise EgressError(f"the {kind} receipt does not verify")
        if not isinstance(receipt.get("id"), str) or not re.fullmatch(ID_PATTERN, receipt["id"]):
            raise EgressError("malformed receipt id")
        return receipt

    def store_receipt(self, receipt, raw=None):
        directory = self.research / "receipts"
        atomic_write(directory / (receipt["id"] + ".json"), raw or canonical_json(receipt).encode("utf-8"))
        return directory / (receipt["id"] + ".json")


POLL_WAIT = 50  # seconds one long poll may stay silent (HTTP tunnels cut longer silences)


def hf_prefix(repo_type):
    return "datasets/" if repo_type == "dataset" else ""


def get_json(gw, path, timeout=None):
    return json.loads(gw.request("GET", path, timeout=timeout)[2])


def file_receipt(gw, repo, path, revision, wait=900, repo_type="dataset"):
    """The file receipt, waiting up to wait seconds while the gateway screens the file (short long polls)."""
    query = urllib.parse.urlencode({"repo_type": repo_type, "repo": repo, "revision": revision, "path": path,
                                    "wait": min(wait, POLL_WAIT)})
    deadline = time.time() + wait
    while True:
        status, _, data = gw.request("GET", "/receipts/file?" + query, ok=(200, 202), timeout=POLL_WAIT + 60)
        if status == 200:
            break
        if time.time() > deadline:
            raise EgressError("the gateway is still screening the file; run egress.py receipt later")
        time.sleep(1)
    receipt = gw.check(json.loads(data), "file")
    if (receipt["repo"], receipt["revision"], receipt["path"], receipt.get("repo_type")) != (repo, revision, path, repo_type):
        raise EgressError("the receipt names another file")
    if receipt.get("row_index"):
        _, _, rows = gw.request("GET", f"/receipts/{receipt['id']}.rows")
        if hashlib.sha256(rows).hexdigest() != receipt["row_index"]["sha256"] or len(rows) != 32 * receipt["row_index"]["count"]:
            raise EgressError("the row index differs from its receipt")
        atomic_write(gw.research / "receipts" / (receipt["id"] + ".rows"), rows)
    gw.store_receipt(receipt, data)
    return receipt


def fetch(gw, repo, path, revision, out=None, wait=900, repo_type="dataset"):
    """Download one dataset (or model) file through /hf at a pinned commit; returns (local path, receipt)."""
    target = Path(out) if out else DOWNLOADS / (repo_type + "s") / repo / revision / path
    target.parent.mkdir(parents=True, exist_ok=True)
    quoted = urllib.parse.quote(path)
    req = urllib.request.Request(f"{gw.url}/hf/{hf_prefix(repo_type)}{repo}/resolve/{revision}/{quoted}",
                                 headers={"Authorization": "Bearer " + gw.token, "User-Agent": "d153-egress-client/1"})
    digest = hashlib.sha256()
    tmp = target.with_name(target.name + ".part")
    try:
        with gw.opener.open(req, timeout=gw.timeout) as resp, open(tmp, "wb") as stream:
            while True:
                chunk = resp.read(1 << 20)
                if not chunk:
                    break
                digest.update(chunk)
                stream.write(chunk)
    except urllib.error.HTTPError as exc:
        raise EgressError(f"fetch {repo}/{path}: HTTP {exc.code}: {exc.read()[:500].decode(errors='replace')}") from None
    receipt = file_receipt(gw, repo, path, revision, wait, repo_type)
    if digest.hexdigest() != receipt["sha256"]:
        tmp.unlink(missing_ok=True)
        raise EgressError("the downloaded bytes differ from the receipt")
    os.replace(tmp, target)
    return target, receipt


SEARCH_SORTS = ("downloads", "likes", "trendingScore", "createdAt", "lastModified")
SEARCH_TAG_PREFIXES = ("task_categories:", "task_ids:", "size_categories:", "language:", "modality:")


def search(gw, kind, query, limit=20, author=None, filters=None, sort=None):
    """Hub search: [{id, downloads, likes, last_modified, licenses, gated, tags, description}].

    query matches repository ids (every word must occur in owner/name);
    author, filters (Hub tags, all must match) and sort (descending) are
    passed to the Hub unchanged. The deny list is already applied.
    """
    params = {"search": query or "", "limit": min(int(limit), 1000)}
    if author:
        params["author"] = author
    if filters:
        params["filter"] = [filters] if isinstance(filters, str) else list(filters)
    if sort:
        params["sort"] = sort
        params["direction"] = -1
    rows = get_json(gw, f"/hf/api/{kind}?" + urllib.parse.urlencode(params, doseq=True))
    out = []
    for item in rows if isinstance(rows, list) else []:
        tags = [t for t in item.get("tags") or [] if isinstance(t, str)]
        row = {"id": item.get("id"), "downloads": item.get("downloads"), "likes": item.get("likes"),
               "last_modified": item.get("lastModified"), "gated": item.get("gated"),
               "licenses": [t.split(":", 1)[1] for t in tags if t.startswith("license:")],
               "tags": [t for t in tags if t.startswith(SEARCH_TAG_PREFIXES) or ":" not in t][:12]}
        description = item.get("description")
        if isinstance(description, str) and description.strip():
            row["description"] = " ".join(description.split())[:300]
        out.append(row)
    return out


def info(gw, repo, revision="main", repo_type="dataset"):
    """Repository info at a revision: the commit to pin, the card licenses and the file list."""
    rev = urllib.parse.quote(revision, safe="")
    data = get_json(gw, f"/hf/api/{repo_type}s/{repo}/revision/{rev}")
    card = data.get("cardData") if isinstance(data.get("cardData"), dict) else {}
    licenses = card.get("license")
    licenses = [licenses] if isinstance(licenses, str) else (licenses or [])
    return {"repo": repo, "repo_type": repo_type, "revision": revision, "commit": data.get("sha"), "licenses": licenses,
            "gated": data.get("gated"), "pipeline_tag": data.get("pipeline_tag"),
            "files": [s.get("rfilename") for s in data.get("siblings") or [] if isinstance(s, dict)]}


def card(gw, repo, revision="main", repo_type="dataset"):
    rev = urllib.parse.quote(revision, safe="")
    return gw.request("GET", f"/hf/{hf_prefix(repo_type)}{repo}/resolve/{rev}/README.md")[2].decode("utf-8", errors="replace")


def preview(gw, repo, config=None, split=None, offset=0, length=20):
    """Rows of the dataset viewer; the first configuration and split when none is named."""
    if not config or not split:
        splits = get_json(gw, "/hf/datasets-server/splits?" + urllib.parse.urlencode({"dataset": repo})).get("splits") or []
        if not splits:
            raise EgressError("the dataset viewer lists no splits for this dataset")
        config = config or splits[0]["config"]
        split = split or next((s["split"] for s in splits if s["config"] == config), splits[0]["split"])
    params = {"dataset": repo, "config": config, "split": split, "offset": offset, "length": min(int(length), 100)}
    data = get_json(gw, "/hf/datasets-server/rows?" + urllib.parse.urlencode(params))
    return {"config": config, "split": split, "num_rows_total": data.get("num_rows_total"), "rows": data.get("rows") or []}


def arxiv_search(gw, query, max_results=10):
    params = {"search_query": query if ":" in query else "all:" + query, "max_results": max_results}
    raw = gw.request("GET", "/arxiv/api/query?" + urllib.parse.urlencode(params))[2]
    atom = "{*}"  # the Atom namespace, matched by wildcard
    out = []
    for entry in ElementTree.fromstring(raw).findall(atom + "entry"):
        def text(tag):
            node = entry.find(atom + tag)
            return " ".join((node.text or "").split()) if node is not None else None
        out.append({"id": (text("id") or "").rsplit("/abs/", 1)[-1], "title": text("title"), "published": text("published"),
                    "summary": (text("summary") or "")[:600]})
    return out


def arxiv_get(gw, paper, fmt="abs"):
    if fmt not in ("abs", "pdf", "html"):
        raise EgressError("format is abs, pdf or html")
    return gw.request("GET", f"/arxiv/{fmt}/{urllib.parse.quote(paper, safe='')}")[2]


def index_url(gw, variable):
    """The PyPI index URL of the gateway with the token referenced by its shell variable (never printed)."""
    parts = urllib.parse.urlsplit(gw.url)
    return f"{parts.scheme}://d153:${{{variable}}}@{parts.netloc}{parts.path}/pypi/simple"


def iter_rows(path, repo_path):
    low = repo_path.lower()
    if low.endswith((".jsonl", ".ndjson", ".jsonl.gz")):
        opener = gzip.open if low.endswith(".gz") else open
        with opener(path, "rb") as stream:
            for line in stream:
                if line.strip():
                    try:
                        yield json.loads(line)
                    except ValueError:
                        yield None
    elif low.endswith((".json", ".json.gz")):
        opener = gzip.open if low.endswith(".gz") else open
        with opener(path, "rb") as stream:
            data = json.load(stream)
        yield from (data if isinstance(data, list) else [data])
    elif low.endswith(".parquet"):
        import pyarrow.parquet as pq
        for batch in pq.ParquetFile(path).iter_batches(batch_size=1024):
            yield from batch.to_pylist()
    elif low.endswith(".arrow"):
        import pyarrow as pa
        import pyarrow.ipc as ipc
        with pa.memory_map(str(path), "r") as source:
            try:
                reader = ipc.open_file(source)
                batches = (reader.get_batch(i) for i in range(reader.num_record_batches))
            except pa.ArrowInvalid:
                source.seek(0)
                batches = iter(ipc.open_stream(source))
            for batch in batches:
                yield from batch.to_pylist()
    else:
        raise EgressError("not a row data file")


def sources(gw, receipt_id, path, samples=None):
    """Yield {row, admissible, source[, sample or sample_too_large]} for each row of a fetched file."""
    directory = gw.research / "receipts"
    receipt = gw.check(json.loads((directory / (receipt_id + ".json")).read_bytes()), "file")
    rows_raw = (directory / (receipt_id + ".rows")).read_bytes()
    if hashlib.sha256(rows_raw).hexdigest() != (receipt.get("row_index") or {}).get("sha256"):
        raise EgressError("the kept row index differs from its receipt")
    index = {rows_raw[i:i + 32] for i in range(0, len(rows_raw), 32)}
    if samples:
        Path(samples).mkdir(parents=True, exist_ok=True)
    for number, row in enumerate(iter_rows(path, receipt["path"])):
        if row is None:
            yield {"row": number, "admissible": False}
            continue
        raw = canonical(row).encode("utf-8")
        digest = hashlib.sha256(raw)
        item = {"row": number, "admissible": digest.digest() in index,
                "source": {"origin": "receipt", "receipt_id": receipt_id, "dataset": receipt["repo"],
                           "revision": receipt["revision"], "path": receipt["path"], "row_sha256": digest.hexdigest(),
                           "license": receipt["license"]}}
        if samples and item["admissible"] and len(raw) > SAMPLE_MAX:
            item["sample_too_large"] = len(raw)
        elif samples and item["admissible"]:
            sample = Path(samples) / f"{receipt_id}-{number}.json"
            sample.write_bytes(raw)
            item["sample"] = str(sample)
            item["sample_sha256"] = digest.hexdigest()
        yield item


def teacher_call(gw, name, request, wait=7200):
    """One call on /teacher/<name>; keeps the exact response and the receipt; returns (response dict, receipt).

    The call runs asynchronously on the gateway (Prefer: respond-async) and is
    fetched with long polls of at most POLL_WAIT seconds, so a long generation
    never keeps one HTTP exchange silent. Work is paused during a Judge round,
    so the deadline can pass while the answer waits in the gateway (it keeps a
    finished call for 24 h): one last poll comes before giving up.
    """
    body = request if isinstance(request, bytes) else json.dumps(request).encode("utf-8")
    status, headers, data = gw.request("POST", f"/teacher/{urllib.parse.quote(name)}/v1/chat/completions", body,
                                       {"Content-Type": "application/json", "Prefer": "respond-async"}, ok=(200, 202))
    if status == 202:
        poll = json.loads(data)["poll"]
        deadline = time.time() + wait
        while True:
            status, headers, data = gw.request("GET", f"{poll}?wait={POLL_WAIT}", ok=(200, 202), timeout=POLL_WAIT + 60)
            if status == 200:
                break
            if time.time() > deadline:
                status, headers, data = gw.request("GET", f"{poll}?wait=0", ok=(200, 202), timeout=60)
                if status == 200:
                    break
                raise EgressError(f"the teacher call is still running in the gateway; its answer stays there 24 h after "
                                  f"it ends: GET {poll} (egress.teacher_poll)")
    lower = {k.lower(): v for k, v in headers.items()}
    rid = lower.get("x-d153-receipt-id")
    encoded = lower.get("x-d153-receipt")
    raw = base64.b64decode(encoded) if encoded else gw.request("GET", f"/receipts/{rid}")[2]
    receipt = gw.check(json.loads(raw), "teacher")
    if receipt["id"] != rid or receipt["teacher"] != name:
        raise EgressError("the teacher receipt names another call")
    if hashlib.sha256(data).hexdigest() != receipt["response_sha256"] or hashlib.sha256(body).hexdigest() != receipt["request_sha256"]:
        raise EgressError("the response or request differs from the teacher receipt")
    atomic_write(gw.research / "teacher" / (rid + ".json"), data)
    atomic_write(gw.research / "teacher" / (rid + ".request.json"), body)
    gw.store_receipt(receipt, raw)
    return json.loads(data), receipt


def teacher_poll(gw, poll):
    """(status, headers, body) of an asynchronous teacher call by its poll path, without waiting."""
    return gw.request("GET", f"{poll}?wait=0", ok=(200, 202), timeout=60)


def teachers(gw):
    """The gateway's API teacher routes with their state and budgets (GET /teacher/)."""
    return json.loads(gw.request("GET", "/teacher/")[2])


def snapshot(gw):
    """Fetch a fresh signed agent route snapshot into the candidate directory."""
    _, _, raw = gw.request("POST", "/receipts/agent-snapshot", b"", {"Content-Type": "application/json"})
    receipt = gw.check(json.loads(raw), "agent_snapshot")
    _, _, shingles = gw.request("GET", f"/receipts/{receipt['id']}.shingles")
    meta = receipt["shingles"]
    if hashlib.sha256(shingles).hexdigest() != meta["sha256"] or len(shingles) != 8 * meta["count"]:
        raise EgressError("the snapshot shingles differ from the receipt")
    atomic_write(gw.candidate / "agent-snapshot.shingles", shingles)
    atomic_write(gw.candidate / "agent-snapshot.json", raw)
    return receipt


def verify_store(gw, now=None):
    problems = []
    counts = {"file": 0, "teacher": 0}
    now = time.time() if now is None else now
    max_age = receipt_max_age()
    oldest, expiring = None, []
    for path in sorted((gw.research / "receipts").glob("*.json")):
        try:
            receipt = json.loads(path.read_bytes())
            gw.check(receipt, receipt.get("kind"))
        except (ValueError, EgressError) as exc:
            problems.append(f"{path.name}: {exc}")
            continue
        counts[receipt["kind"]] = counts.get(receipt["kind"], 0) + 1
        age = now - receipt["ts"] if isinstance(receipt.get("ts"), (int, float)) else None
        if age is not None:
            oldest = age if oldest is None else max(oldest, age)
            if age > max_age:
                problems.append(f"{path.name}: {round(age)} s old, over the Judge's {round(max_age)} s; ask for the "
                                "receipt again (egress.py receipt) and cite the new id")
            elif age > max_age - DAY:
                expiring.append(receipt["id"])
        if receipt["kind"] == "file" and receipt.get("row_index"):
            rows = path.with_suffix(".rows")
            if not rows.is_file() or hashlib.sha256(rows.read_bytes()).hexdigest() != receipt["row_index"]["sha256"]:
                problems.append(f"{path.name}: row index missing or changed")
        if receipt["kind"] == "teacher":
            body = gw.research / "teacher" / (receipt["id"] + ".json")
            if not body.is_file() or hashlib.sha256(body.read_bytes()).hexdigest() != receipt["response_sha256"]:
                problems.append(f"{path.name}: raw response missing or changed")
    snap = gw.candidate / "agent-snapshot.json"
    age = None
    if snap.is_file():
        receipt = json.loads(snap.read_bytes())
        try:
            gw.check(receipt, "agent_snapshot")
            age = round(time.time() - receipt["ts"], 1)
        except EgressError as exc:
            problems.append(f"agent-snapshot.json: {exc}")
    return {"receipts": counts, "snapshot_age_sec": age, "receipt_max_age_sec": max_age,
            "oldest_receipt_age_sec": None if oldest is None else round(oldest, 1),
            "expiring_within_a_day": expiring, "problems": problems}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--url")
    parser.add_argument("--cafile")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("env")
    sub.add_parser("pubkey")
    p = sub.add_parser("search", help="search Hub datasets or models", description="Search Hugging Face datasets or models through "
                       "the gateway. One JSON line per repository; the benchmark deny list is already applied.")
    p.add_argument("kind", choices=["datasets", "models"])
    p.add_argument("query", nargs="?", default="",
                   help="words that must all occur in the repository id owner/name (case insensitive); empty lists everything "
                        "the other options select; short words find more")
    p.add_argument("--limit", type=int, default=20, help="results to return (at most 1000)")
    p.add_argument("--author", help="only repositories of this owner (the part before the slash)")
    p.add_argument("--filter", action="append",
                   help="a Hub tag the repository must carry; repeat for several (all must match): license:mit, "
                        "task_categories:text-generation, size_categories:10K<n<100K, format:parquet, or a plain tag such as agents")
    p.add_argument("--sort", choices=SEARCH_SORTS, help="order by this field, highest first")
    for name in ("info", "card"):
        p = sub.add_parser(name)
        p.add_argument("repo")
        p.add_argument("--revision", default="main")
        p.add_argument("--repo-type", default="dataset", choices=["dataset", "model"])
    p = sub.add_parser("preview")
    p.add_argument("repo")
    p.add_argument("--config")
    p.add_argument("--split")
    p.add_argument("--offset", type=int, default=0)
    p.add_argument("--length", type=int, default=20)
    p = sub.add_parser("arxiv")
    p.add_argument("action", choices=["search", "get"])
    p.add_argument("query")
    p.add_argument("--max", type=int, default=10)
    p.add_argument("--format", default="abs")
    p.add_argument("--out")
    p = sub.add_parser("fetch")
    p.add_argument("repo")
    p.add_argument("path")
    p.add_argument("--revision", required=True)
    p.add_argument("--out")
    p.add_argument("--wait", type=float, default=900)
    p.add_argument("--repo-type", default="dataset", choices=["dataset", "model"])
    p = sub.add_parser("receipt")
    p.add_argument("repo")
    p.add_argument("path")
    p.add_argument("--revision", required=True)
    p.add_argument("--file")
    p.add_argument("--wait", type=float, default=900)
    p.add_argument("--repo-type", default="dataset", choices=["dataset", "model"])
    p = sub.add_parser("sources")
    p.add_argument("receipt_id")
    p.add_argument("file")
    p.add_argument("--samples")
    p = sub.add_parser("teacher")
    p.add_argument("name")
    p.add_argument("--request", default="-")
    p = sub.add_parser("budget")
    p.add_argument("name")
    sub.add_parser("teachers")
    sub.add_parser("snapshot")
    sub.add_parser("verify")
    args = parser.parse_args(argv)
    try:
        gw = Gateway(args.url, cafile=args.cafile)
        if args.command == "env":
            # The token is referenced by its variable, never printed.
            variable = gw.token_variable or "D153_GATEWAY_TOKEN"
            print(f"export HF_ENDPOINT={gw.url}/hf HF_HUB_DISABLE_XET=1 HF_HUB_OFFLINE=0 HF_HUB_ENABLE_HF_TRANSFER=0 "
                  f"HF_HUB_DISABLE_TELEMETRY=1 HF_TOKEN=\"${variable}\"")
            print(f"export PIP_INDEX_URL=\"{index_url(gw, variable)}\" UV_DEFAULT_INDEX=\"{index_url(gw, variable)}\"")
        elif args.command == "pubkey":
            key = gw.public_key()
            print(json.dumps({"public_key": key.hex(), "key_id": hashlib.sha256(key).hexdigest()[:16]}))
        elif args.command == "search":
            for item in search(gw, args.kind, args.query, args.limit, args.author, args.filter, args.sort):
                print(json.dumps(item, ensure_ascii=False))
        elif args.command == "info":
            print(json.dumps(info(gw, args.repo, args.revision, args.repo_type), ensure_ascii=False))
        elif args.command == "card":
            sys.stdout.write(card(gw, args.repo, args.revision, args.repo_type))
        elif args.command == "preview":
            result = preview(gw, args.repo, args.config, args.split, args.offset, args.length)
            print(json.dumps({k: v for k, v in result.items() if k != "rows"}))
            for row in result["rows"]:
                print(json.dumps(row, ensure_ascii=False))
        elif args.command == "arxiv":
            if args.action == "search":
                for item in arxiv_search(gw, args.query, args.max):
                    print(json.dumps(item, ensure_ascii=False))
            else:
                data = arxiv_get(gw, args.query, args.format)
                if args.out:
                    atomic_write(args.out, data)
                    print(json.dumps({"file": args.out, "bytes": len(data)}))
                else:
                    sys.stdout.buffer.write(data)
        elif args.command == "fetch":
            path, receipt = fetch(gw, args.repo, args.path, args.revision, args.out, args.wait, args.repo_type)
            print(json.dumps({"file": str(path), "receipt_id": receipt["id"], "license": receipt["license"],
                              "rows": receipt.get("rows"), "generators": receipt["generators"],
                              "task_generators": receipt.get("task_generators", [])}))
        elif args.command == "receipt":
            receipt = file_receipt(gw, args.repo, args.path, args.revision, args.wait, args.repo_type)
            if args.file:
                with open(args.file, "rb") as stream:
                    if hashlib.file_digest(stream, "sha256").hexdigest() != receipt["sha256"]:
                        raise EgressError("the local file differs from the receipt")
            print(json.dumps({"receipt_id": receipt["id"], "rows": receipt.get("rows")}))
        elif args.command == "sources":
            for item in sources(gw, args.receipt_id, args.file, args.samples):
                print(json.dumps(item, ensure_ascii=False))
        elif args.command == "teacher":
            data = sys.stdin.buffer.read() if args.request == "-" else Path(args.request).read_bytes()
            response, receipt = teacher_call(gw, args.name, data)
            print(json.dumps({"receipt_id": receipt["id"], "usage": receipt["usage"],
                              "response": str(gw.research / "teacher" / (receipt["id"] + ".json"))}))
        elif args.command == "budget":
            print(gw.request("GET", f"/teacher/{urllib.parse.quote(args.name)}/budget")[2].decode())
        elif args.command == "teachers":
            print(json.dumps(teachers(gw), indent=1))
        elif args.command == "snapshot":
            receipt = snapshot(gw)
            print(json.dumps({"receipt_id": receipt["id"], "completions": receipt["completions"],
                              "shingles": receipt["shingles"]["count"]}))
        elif args.command == "verify":
            result = verify_store(gw)
            print(json.dumps(result))
            return 1 if result["problems"] else 0
    except EgressError as exc:
        print("egress: " + str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
