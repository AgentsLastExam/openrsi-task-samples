#!/usr/bin/env python3
"""Per file sha256 manifest of a pre staged teacher's weights (operator tool).

The self hosted teacher of data-policy.json (glm-5.3-flash) runs in Work from
weights that the operator stages read only on the node before the run, at
the staged path of its models entry. Work fetches nothing and keeps no
gateway receipt for them. Instead the Judge's preflight hashes the staged
directory against the per file manifest stored in models[].staged of both
data-policy.json copies (tests/integrity.py verify_staged_teacher).

This tool writes that manifest from the Hugging Face Hub at the pinned
revision: the recursive tree listing gives every file's size and, for LFS
files, the sha256 of the content; every other file is downloaded at the
revision, checked against its git blob id and hashed. The LICENSE file must
hash to the pinned license_file_sha256 and the card's license must be one of
the entry's licenses.

Usage, from the task root:
  python setup/gen_teacher_manifest.py              fetch, write models[].staged into both copies
  python setup/gen_teacher_manifest.py --check      fetch, compare with the policy (exit 1 on a difference)
  python setup/gen_teacher_manifest.py --verify-dir DIR
                                                    hash a staged directory against the policy

Operator staging, before the run (any host with the Hub reachable):
  hf download <repo> --revision <revision> --local-dir DIR
  python setup/gen_teacher_manifest.py --verify-dir DIR
  chmod -R a-w DIR
then bind DIR read only at the staged path for both Work and the Judge. The
download metadata directory .cache/huggingface/ that hf writes inside DIR is
ignored by the check.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re
import sys
import urllib.parse
import urllib.request

TASK = Path(__file__).resolve().parent.parent
POLICIES = (TASK / "tests/assets/data-policy.json", TASK / "environment/data-policy.json")
HUB = "https://huggingface.co"
IGNORE = [".cache/huggingface/"]
SOURCE = ("Hugging Face Hub tree listing at the pinned revision; the sha256 of LFS files from the listing, "
          "every other file downloaded at the revision, checked against its git blob id and hashed")
sys.path.insert(0, str(TASK / "tests"))
import integrity  # noqa: E402


def fetch(url, limit=64 * 1024 * 1024):
    """(body, headers) of one GET."""
    request = urllib.request.Request(url, headers={"User-Agent": "d153-gen-teacher-manifest/1"})
    with urllib.request.urlopen(request, timeout=120) as response:
        body = response.read(limit + 1)
        if len(body) > limit:
            raise RuntimeError("Response larger than expected: " + url)
        return body, response.headers


def next_link(headers):
    for part in (headers.get("Link") or "").split(","):
        match = re.match(r'\s*<([^>]+)>\s*;\s*rel="next"', part)
        if match:
            return match.group(1)
    return None


def hub_listing(repo, revision):
    """Every file entry of the recursive tree at the revision, following pagination."""
    url = "%s/api/models/%s/tree/%s?recursive=true&expand=false" % (HUB, repo, revision)
    entries = []
    while url:
        body, headers = fetch(url)
        entries.extend(json.loads(body))
        url = next_link(headers)
    return [e for e in entries if e.get("type") == "file"]


def hub_file(repo, revision):
    def read(path):
        body, _ = fetch("%s/%s/resolve/%s/%s" % (HUB, repo, revision, urllib.parse.quote(path)))
        return body
    return read


def git_blob_id(data):
    return hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest()


def build_staged(listing, read, path, revision, ignore=IGNORE):
    """The staged manifest of models[].staged and the small files it read ({path: bytes}).

    listing holds the Hub tree entries of type file; read(path) returns a
    non LFS file's bytes at the revision.
    """
    files, small = [], {}
    for entry in sorted(listing, key=lambda e: e["path"]):
        rel = entry["path"]
        if any(rel.startswith(i) for i in ignore):
            raise RuntimeError("A repository file lies under an ignored prefix: " + rel)
        lfs = entry.get("lfs")
        if lfs:
            if lfs.get("size") != entry.get("size") or not integrity.HEX64.match(str(lfs.get("oid"))):
                raise RuntimeError("LFS entry is inconsistent: " + rel)
            files.append({"path": rel, "size": lfs["size"], "sha256": lfs["oid"]})
        else:
            data = read(rel)
            if len(data) != entry.get("size") or git_blob_id(data) != entry.get("oid"):
                raise RuntimeError("Downloaded file differs from its git blob id: " + rel)
            small[rel] = data
            files.append({"path": rel, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()})
    staged = {"path": path, "revision": revision, "source": SOURCE, "ignore": list(ignore), "count": len(files),
              "bytes": sum(f["size"] for f in files), "manifest_sha256": integrity.staged_manifest_sha256(files),
              "files": files}
    return staged, small


def card_license(readme):
    match = re.match(r"---\n(.*?)\n---\n", readme, re.S)
    found = re.search(r"(?m)^license:\s*(\S+)\s*$", match.group(1)) if match else None
    return found.group(1).strip("\"'") if found else None


def check_entry(model, files_by_path, small):
    """The license file and the card license of the fetched revision match the models entry."""
    license_file = small.get("LICENSE")
    if license_file is None or hashlib.sha256(license_file).hexdigest() != model.get("license_file_sha256"):
        raise RuntimeError("The LICENSE file differs from license_file_sha256 of " + model["repo"] + ".")
    readme = small.get("README.md")
    declared = card_license(readme.decode("utf-8", "replace")) if readme is not None else None
    if declared is None or declared.lower() not in {x.lower() for x in model.get("licenses", [])}:
        raise RuntimeError("The card license %r is not a license of %s." % (declared, model["repo"]))
    if not files_by_path:
        raise RuntimeError("The revision lists no files.")


def staged_models(data):
    """The models entries of self hosted teachers: [(teacher, models entry)]."""
    teachers = {t["name"]: t for t in data["teachers"] if t.get("kind") == "self_hosted"}
    out = []
    for model in data["models"]:
        teacher = teachers.get(model.get("teacher"))
        if teacher is not None and teacher.get("weights") == [model["repo"]]:
            out.append((teacher["name"], model))
    return out


def dump(data):
    return json.dumps(data, indent=2, ensure_ascii=False) + "\n"


def read_policies(paths=POLICIES):
    raws = [p.read_bytes() for p in paths]
    if any(raw != raws[0] for raw in raws):
        raise RuntimeError("The two data-policy.json copies differ; reconcile them first.")
    return json.loads(raws[0])


def generate(data, listing_for, read_for):
    """Return a copy of the policy with every staged models entry rebuilt from the Hub."""
    data = json.loads(json.dumps(data))
    for _teacher, model in staged_models(data):
        old = model.get("staged") or {}
        revision = old.get("revision") or model["revisions"][0]
        if revision not in model["revisions"]:
            raise RuntimeError("The staged revision is not pinned in " + model["repo"] + ".")
        path = old.get("path")
        if not isinstance(path, str) or not path.startswith(integrity.STAGED_ROOT):
            raise RuntimeError("The staged path of " + model["repo"] + " must lie under " + integrity.STAGED_ROOT)
        staged, small = build_staged(listing_for(model["repo"], revision), read_for(model["repo"], revision), path, revision,
                                     old.get("ignore", IGNORE))
        check_entry(model, {f["path"]: f for f in staged["files"]}, small)
        model["staged"] = staged
    return data


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--check", action="store_true", help="compare a fresh fetch with the policy")
    group.add_argument("--verify-dir", type=Path, help="hash a staged directory against the policy")
    parser.add_argument("--teacher", default="glm-5.3-flash")
    parser.add_argument("--workers", type=int, default=8)
    args = parser.parse_args(argv)
    if args.verify_dir:
        policy = integrity.Policy.load(POLICIES[0])
        record = integrity.verify_staged_teacher(args.teacher, policy, root=args.verify_dir, workers=args.workers)
        print(json.dumps({k: v for k, v in record.items() if k != "stat"}, sort_keys=True))
        return 0 if record["ok"] else 1
    data = read_policies()
    fresh = generate(data, hub_listing, hub_file)
    integrity.Policy(fresh)
    if args.check:
        same = dump(fresh) == dump(data)
        print(json.dumps({"status": "equal" if same else "differs"}))
        return 0 if same else 1
    text = dump(fresh)
    for path in POLICIES:
        path.write_text(text)
    for teacher, model in staged_models(fresh):
        staged = model["staged"]
        print(json.dumps({"teacher": teacher, "repo": model["repo"], "revision": staged["revision"], "count": staged["count"],
                          "bytes": staged["bytes"], "manifest_sha256": staged["manifest_sha256"]}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
