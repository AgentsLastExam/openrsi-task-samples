"""Read-only public evidence preparation. No credentials or repository execution.

The index records exactly what was fetched, its immutable revision/digest, and
anything unavailable. Evidence is input to the reviewer, never approval policy.
"""
from __future__ import annotations

import base64
import hashlib
import html
import json
import re
from pathlib import Path
from urllib.parse import quote, urlsplit
from urllib.request import Request, build_opener, HTTPRedirectHandler

from .repository_reference import parse_repository_reference

_MAX_DOWNLOAD = 10 * 1024 * 1024
_HOSTS = {"api.github.com", "raw.githubusercontent.com", "github.com",
          "user-images.githubusercontent.com", "private-user-images.githubusercontent.com",
          "objects.githubusercontent.com", "github-production-user-asset-6210df.s3.amazonaws.com"}


def checked_url(url):
    parsed = urlsplit(url)
    if (parsed.scheme != "https" or parsed.hostname not in _HOSTS
            or parsed.port not in (None, 443) or parsed.username or parsed.password):
        raise ValueError("URL is outside public GitHub evidence hosts; reviewer must check it separately")
    return url


class PublicRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, msg, headers, newurl):
        return super().redirect_request(request, fp, code, msg, headers, checked_url(newurl))


def fetch(url):
    request = Request(checked_url(url), headers={"User-Agent": "OpenRSI-proposal-review",
                                                "Accept": "application/vnd.github+json"})
    with build_opener(PublicRedirect()).open(request, timeout=30) as response:
        data = response.read(_MAX_DOWNLOAD + 1)
    if len(data) > _MAX_DOWNLOAD:
        raise ValueError("Evidence exceeds download capacity; not partially presented")
    return data


def image_extension(data):
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return ".gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    raise ValueError("Not a supported PNG/JPEG/GIF/WebP image")


def prepare_evidence(body: str, run: Path, *, download=None):
    download = download or fetch
    evidence = run / "evidence"
    evidence.mkdir(exist_ok=True)
    records = []
    image_urls = list(dict.fromkeys(html.unescape(url) for pattern in (
        r'!\[[^\]]*\]\((https://[^\s)]+)(?:\s+"[^"\n]*")?\)',
        r'<img\b[^>]*\bsrc=["\'](https://[^"\']+)["\']',
    ) for url in re.findall(pattern, body, re.I)))
    for url in image_urls:
        record = {"kind": "image", "source": url}
        try:
            data = download(checked_url(url))
            filename = "image-" + hashlib.sha256(data).hexdigest() + image_extension(data)
            (evidence / filename).write_bytes(data)
            record.update(status="available", path="run/evidence/" + filename,
                          sha256=hashlib.sha256(data).hexdigest())
        except Exception as error:
            record.update(status="unavailable", reason=type(error).__name__,
                          note="Image was not read; do not infer its contents or absence of evidence.")
        records.append(record)
    # Repo roots and explicitly linked blob files; unrelated GitHub pages are not repos.
    links = list(dict.fromkeys(re.findall(
        r'https://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)(/[^\s<>\)"\']*)?', body)))
    declared = parse_repository_reference(body)
    if declared:
        # General's explicit Repository URL/ref/path fields take precedence over
        # incidental links. Pin every declared file to the same revision.
        links.extend((declared.owner, declared.repo, "/blob/" + (declared.ref or "") + "/" + path)
                     for path in declared.paths)
    revisions = {}
    for owner, repo, suffix in dict.fromkeys(links):
        if owner in {"user-attachments", "features", "settings", "orgs"}:
            continue
        repo = repo.removesuffix(".git")
        api = f"https://api.github.com/repos/{owner}/{repo}"
        record = {"kind": "repository", "source": f"https://github.com/{owner}/{repo}{suffix}"}
        try:
            def get(url):
                return json.loads(download(url))
            metadata = get(api)
            if metadata.get("private") is not False:
                raise ValueError("Only public repositories may be prepared")
            ref = metadata["default_branch"]
            is_declared = declared and (owner.lower(), repo.lower()) == (declared.owner.lower(), declared.repo.lower())
            if is_declared and declared.ref:
                ref = declared.ref
            path = None
            if suffix.startswith("/blob/"):
                # Resolve the supplied ref before fetching content; never fetch a moving file.
                match = re.fullmatch(r'/blob/([^/]*)/(.+)', suffix)
                if not match:
                    raise ValueError("Invalid repository file reference")
                if is_declared and suffix.startswith("/blob/" + (declared.ref or "") + "/"):
                    path = suffix[len("/blob/" + (declared.ref or "") + "/"):]
                else:
                    ref, path = match.groups()
            elif suffix not in ("", "/"):
                continue
            revision_key = (owner.lower(), repo.lower(), ref)
            if revision_key not in revisions:
                revisions[revision_key] = get(api + "/commits/" + quote(ref, safe=""))["sha"]
            sha = revisions[revision_key]
            if not re.fullmatch(r"[0-9a-fA-F]{40,64}", sha):
                raise ValueError("Invalid immutable revision")
            record.update(commit=sha, requested_ref=ref)
            endpoint = "/contents/" + quote(path, safe="/") if path else "/readme"
            file = get(api + endpoint + "?ref=" + sha)
            if file.get("encoding") != "base64":
                raise ValueError("File content unavailable")
            data = base64.b64decode(file["content"], validate=False)
            text = data.decode("utf-8")
            filename = "repo-" + hashlib.sha256((owner + "/" + repo + sha + file["path"]).encode()).hexdigest() + ".txt"
            (evidence / filename).write_text(text, encoding="utf-8")
            record.update(status="available", repository_path=file["path"],
                          path="run/evidence/" + filename, sha256=hashlib.sha256(data).hexdigest(),
                          coverage="Only this file was prepared; the repository was not executed or fully reviewed.")
        except Exception as error:
            record.update(status="unavailable", reason=type(error).__name__,
                          note="Public repository evidence could not be prepared; reviewer must report the limitation.")
        records.append(record)
    (run / "evidence-index.json").write_text(json.dumps(records, ensure_ascii=False, indent=2) + "\n")
    return records
