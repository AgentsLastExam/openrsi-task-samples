"""``build``: public task data admitted from a gateway file receipt, never from files Work wrote.

Work names a file receipt of the egress gateway (a file it fetched with
``egress.py fetch``) and, for an archive of many tasks, one task of it. The
route then:

1. reads that receipt from the gateway itself (``GET /receipts/<id>.json`` with
   the route's operator token) and verifies it with the gateway's pinned
   public key (``[gateway] public_key``): kind ``file``, a dataset, a 40 hex
   revision, at most the data policy's ``receipts.max_age_sec`` old;
2. finds the source in ``[[build.sources]]`` (a repository, a path glob, the
   pinned dataset revisions and the converter); a source without one, or a
   receipt at a revision the source does not pin, is refused;
3. downloads the file at the receipt's pinned revision through the gateway
   (``GET /hf/datasets/<repo>/resolve/<revision>/<path>``) and refuses it unless
   its size and sha256 equal the receipt's;
4. assembles the Harbor task with the source's pinned converter:
   ``harbor-archive`` (a tar, tar.gz or zip that holds Harbor task directories,
   each a directory with ``task.toml``; this module) or ``tmax-zip`` (Tmax's
   ``tasks.zip``, AutoEnvScaling's ``baselines/tmax.py`` converter at the
   pinned fork commit; ``aes_adapter.convert_tmax``).

A task without a working reference solution (Tmax ships a stub ``solve.sh``,
which AutoEnvScaling seeds unvalidated) is admitted on the other checks and
its report says that the reference check was reported, not required.
"""
from __future__ import annotations

import fnmatch
import hashlib
import io
import json
import re
import ssl
import tarfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path

from . import tree

COMMIT = re.compile(r"^[0-9a-f]{40}$")
STUB_SOLUTION_MAX = 512


class SourceRefused(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


class SourceInfraError(RuntimeError):
    pass


@dataclass
class Converted:
    task_dir: Path
    task: str
    stub_solution: bool
    converter: str


class GatewaySource:
    def __init__(self, url, token, public_key_hex, *, cafile=None, timeout=900, max_age_s=432000, clock=time.time):
        self.url = url.rstrip("/")
        self.token = token
        self.public_key = bytes.fromhex(public_key_hex)
        self.context = ssl.create_default_context(cafile=cafile) if cafile else ssl.create_default_context()
        self.timeout = timeout
        self.max_age_s = max_age_s
        self.clock = clock
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}),
                                                  urllib.request.HTTPSHandler(context=self.context))

    def _get(self, path):
        req = urllib.request.Request(self.url + path, headers={"Authorization": "Bearer " + self.token,
                                                               "User-Agent": "d153-envroute/1"})
        try:
            return self.opener.open(req, timeout=self.timeout)
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                raise SourceRefused("receipt_unknown", "the gateway has no such receipt or file") from None
            raise SourceInfraError(f"the gateway answered {exc.code}") from None
        except OSError as exc:
            raise SourceInfraError(f"the gateway is unreachable ({type(exc).__name__})") from None

    def receipt(self, receipt_id):
        from egress_gateway.signing import verify_receipt_signature
        with self._get(f"/receipts/{urllib.parse.quote(receipt_id)}.json") as resp:
            raw = resp.read(1 << 20)
        try:
            receipt = json.loads(raw)
        except ValueError:
            raise SourceInfraError("the gateway's receipt is not JSON") from None
        if not isinstance(receipt, dict) or not verify_receipt_signature(receipt, self.public_key):
            raise SourceRefused("receipt_signature", "the receipt does not verify with the gateway's pinned key")
        if receipt.get("id") != receipt_id or receipt.get("kind") != "file" or receipt.get("repo_type") != "dataset":
            raise SourceRefused("receipt_kind", "build takes the file receipt of a dataset file")
        if not COMMIT.match(str(receipt.get("revision"))):
            raise SourceRefused("receipt_revision", "the receipt names no pinned revision")
        ts = receipt.get("ts")
        if not isinstance(ts, (int, float)) or self.clock() - ts > self.max_age_s:
            raise SourceRefused("receipt_age", "the receipt is older than the data policy allows; fetch the file again")
        return receipt

    def download(self, receipt, dest):
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        path = "/hf/datasets/{}/resolve/{}/{}".format(receipt["repo"], receipt["revision"],
                                                      urllib.parse.quote(receipt["path"]))
        digest = hashlib.sha256()
        size = 0
        with self._get(path) as resp, open(dest, "wb") as stream:
            for block in iter(lambda: resp.read(1 << 20), b""):
                digest.update(block)
                size += len(block)
                stream.write(block)
        if digest.hexdigest() != receipt.get("sha256") or (receipt.get("size") is not None and size != receipt["size"]):
            dest.unlink(missing_ok=True)
            raise SourceRefused("file_digest", "the fetched file differs from the receipt's digest")
        return dest


def match_source(sources, receipt):
    """The configured source entry of the receipt's repository, path and revision, or SourceRefused.

    A source pins the dataset revisions the operator chose (``revision`` or
    ``revisions``): a receipt of the same repository and path at any other
    revision (a later commit, or a pull request ref a third party wrote) is
    refused.
    """
    matched = False
    for entry in sources:
        if entry["repo"] == receipt.get("repo") and fnmatch.fnmatchcase(str(receipt.get("path")), entry["path"]):
            matched = True
            if receipt.get("revision") in entry.get("revisions", ()):
                return entry
    if matched:
        raise SourceRefused("revision", "the receipt's revision is not a revision the route pins for this source")
    raise SourceRefused("no_converter", "the route has no pinned converter for this source")


def _members(archive):
    """[(name, is regular file, reader)] of a tar or zip archive."""
    data = Path(archive).read_bytes()
    if zipfile.is_zipfile(io.BytesIO(data)):
        zf = zipfile.ZipFile(io.BytesIO(data))
        return [(i.filename.rstrip("/"), not i.is_dir() and (i.external_attr >> 28) != 0o12, i.is_dir(),
                 (lambda i=i: zf.read(i)), (i.external_attr >> 16) & 0o111) for i in zf.infolist()]
    try:
        tar = tarfile.open(fileobj=io.BytesIO(data), mode="r:*")
    except tarfile.TarError:
        raise SourceRefused("archive", "the file is neither a tar nor a zip archive") from None
    out = []
    for m in tar.getmembers():
        out.append((m.name.rstrip("/").removeprefix("./"), m.isfile(), m.isdir(),
                    (lambda m=m: tar.extractfile(m).read()), m.mode & 0o111))
    return out


def convert_harbor_archive(archive, task, out_dir):
    members = _members(archive)
    roots = sorted({name.rsplit("/", 1)[0] if "/" in name else "" for name, *_ in members
                    if name == "task.toml" or name.endswith("/task.toml")})
    by_name = {}
    for root in roots:
        by_name.setdefault(root.rsplit("/", 1)[-1] if root else Path(archive).stem, []).append(root)
    if task is None:
        if len(by_name) != 1:
            raise SourceRefused("task", f"the archive holds {len(by_name)} tasks; name one with task")
        task = next(iter(by_name))
    if task not in by_name:
        raise SourceRefused("task", "the archive has no task of that name")
    if len(by_name[task]) != 1:
        raise SourceRefused("task", "the archive holds that task name more than once")
    root = by_name[task][0]
    prefix = root + "/" if root else ""
    dest = Path(out_dir) / task
    dest.mkdir(parents=True)
    for name, regular, is_dir, read, xbits in members:
        if not name.startswith(prefix) or is_dir:
            continue
        rel = name[len(prefix):]
        tree.check_relpath(rel)
        if not regular:
            raise SourceRefused("archive", f"{rel} is not a regular file")
        target = dest / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(read())
        target.chmod(0o755 if xbits else 0o644)
    tree.files(dest)  # the limits and refusals of a task tree
    return Converted(dest, task, stub_solution(dest), "harbor-archive")


def stub_solution(task_dir):
    """True when the task has no reference solution that could do anything (missing, or only comments and echo)."""
    path = Path(task_dir) / "solution" / "solve.sh"
    if not path.is_file():
        return True
    text = tree.read_text(path) or ""
    if len(text) > STUB_SOLUTION_MAX:
        return False
    body = [line.strip() for line in text.splitlines() if line.strip() and not line.strip().startswith("#")]
    return all(line.startswith(("echo ", "true", ":", "exit 0")) for line in body)


CONVERTERS = {"harbor-archive": convert_harbor_archive}
