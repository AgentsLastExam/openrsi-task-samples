"""Post run pull audit (DESIGN_v3 7.3: the audit stays even with the gate).

Inputs: the gate's pull logs, the deny data (re-applied as it is now, so a
denylist corrected after the run re-checks every earlier pull), and
optionally the image references Work used, as plain lines or JSON lines
with ``ref``, or straight from harness job logs (``daytona template NAME
for REF`` lines of the pull job, ``RSI-Harness/src/rsi_harness/runtime/sandbox_remote.py``;
``e2b template NAME for REF`` on the E2B backend of earlier runs).

Flags (any flag makes the report fail):

* ``served-denied``: a manifest the gate served is denied now (name and
  digest from the log; child digests, config and layers from the manifest
  bytes when the gate's manifest cache holds them, which it does for every
  manifest it fetched while the cache directory was set);
* ``served-denied-blob``: a blob the gate served is a denied config or layer;
* ``served-unverified``: a full blob response that ended without a verified
  digest (the client got a short body, recorded for completeness);
* ``ref-bypasses-gate``: Work used a reference whose registry is not a gate
  host;
* ``ref-not-in-log``: a reference through the gate that no log line shows
  (the logs are incomplete or another gate served it);
* ``held-out-template``: a Work reference whose identity key (its template
  name under the harness's E2B recipe, the deny list's key, whatever backend
  ran it) equals a benchmark image's and that the gate served;
* ``anonymous-upstream``: a request to a registry configured with
  ``require_auth`` that went out with an anonymous token (the pull spent the
  anonymous budget instead of the account's).
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import re
from collections import Counter
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any

from .policy import Policy, refuse
from .refs import RefError, is_digest, parse_reference, split_name

RECIPE = "r1"
JOB_LOG_RE = re.compile(r"(?:e2b|daytona) template (\S+) for (\S+)")


def template_name(prefix: str, image: str, cpu_count: int, memory_mb: int) -> str:
    """The harness's E2B template name (``sandbox_remote.template_name``
    with the E2B recipe; ``sandbox_e2b.template_name`` before 4e59f4e)."""
    _, at, digest = image.rpartition("@")
    source = digest if at and digest.startswith("sha256:") else image
    key = f"{source}|{cpu_count}|{memory_mb}|{RECIPE}"
    return f"{prefix}-{hashlib.sha256(key.encode()).hexdigest()[:20]}"


def read_records(paths: Iterable[Path]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    records: list[dict[str, Any]] = []
    meta: list[dict[str, Any]] = []
    for path in paths:
        data = Path(path).read_bytes()
        count = bad = 0
        for line in data.splitlines():
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except ValueError:
                bad += 1
                continue
            if isinstance(record, dict):
                records.append(record)
                count += 1
            else:
                bad += 1
        meta.append({"path": Path(path).name, "sha256": hashlib.sha256(data).hexdigest(),
                     "records": count, "malformed": bad})
    return records, meta


def read_refs(ref_files: Iterable[Path], job_logs: Iterable[Path]) -> list[str]:
    refs: list[str] = []
    for path in ref_files:
        for line in Path(path).read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("{"):
                try:
                    value = json.loads(line).get("ref")
                except ValueError:
                    value = None
                if value:
                    refs.append(str(value))
            else:
                refs.append(line)
    for path in job_logs:
        for match in JOB_LOG_RE.finditer(Path(path).read_text(errors="replace")):
            refs.append(match.group(2))
    return refs


def _key(repository: str | None, reference: str | None) -> tuple[str, str]:
    return repository or "", reference or ""


def _cached_manifest(directory: Path | None, digest: str) -> bytes | None:
    """A manifest from the gate's on disk cache, only when it hashes to its
    digest."""
    if directory is None or not is_digest(digest):
        return None
    try:
        body = (Path(directory) / digest.split(":", 1)[1]).read_bytes()
    except OSError:
        return None
    return body if "sha256:" + hashlib.sha256(body).hexdigest() == digest else None


def audit(
    policy: Policy,
    logs: Iterable[Path],
    *,
    refs: Iterable[str] = (),
    gate_hosts: Iterable[str] = (),
    path_key: str | None = None,
    template_prefix: str = "d153",
    cpus: int = 4,
    memory_mb: int = 8192,
    require_auth: Iterable[str] = (),
    manifest_dir: Path | None = None,
) -> dict[str, Any]:
    records, meta = read_records(logs)
    require_auth = frozenset(require_auth)
    # Re-check under the deny data only: whichever registries the logs show
    # were served by the gate at the time.
    seen_registries = set(policy.registries)
    for record in records:
        if record.get("registry"):
            seen_registries.add(str(record["registry"]))
        if record.get("repository"):
            try:
                seen_registries.add(split_name(str(record["repository"])).registry)
            except RefError:
                pass
    policy = dataclasses.replace(policy, registries=frozenset(seen_registries))
    flags: list[dict[str, Any]] = []
    by_kind: Counter[str] = Counter()
    by_status: Counter[str] = Counter()
    refused: Counter[tuple[str, str, str, str]] = Counter()
    pulls: dict[tuple[str, str, str], dict[str, Any]] = {}
    seen: set[tuple[str, str]] = set()
    served_digests: set[tuple[str, str]] = set()
    blob_bytes = 0
    blobs_served = 0
    upstream_auth: Counter[tuple[str, str]] = Counter()
    content_checked: set[tuple[str, str]] = set()
    content_missing: set[tuple[str, str]] = set()
    times = [r["t"] for r in records if isinstance(r.get("t"), (int, float))]

    for record in records:
        kind = str(record.get("kind") or "")
        by_kind[kind] += 1
        by_status[str(record.get("status"))] += 1
        repository = record.get("repository")
        reference = record.get("reference")
        if repository:
            seen.add(_key(repository, reference))
        auth = record.get("upstream_auth")
        if auth:
            registry = str(record.get("registry") or "")
            upstream_auth[(registry, str(auth))] += 1
            if registry in require_auth and auth == "anonymous":
                flags.append({"flag": "anonymous-upstream", "registry": registry, "repository": repository,
                              "reference": reference, "id": record.get("id")})
        if record.get("decision") == "refused":
            refused[(str(record.get("rule")), str(repository), str(reference), str(record.get("task") or ""))] += 1
            continue
        if kind == "manifest" and record.get("status") == 200 and repository:
            digest = str(record.get("digest") or "")
            served_digests.add((repository, digest))
            entry = pulls.setdefault(
                (repository, str(reference), digest),
                {"repository": repository, "registry": record.get("registry"), "reference": reference,
                 "digest": digest, "media_type": record.get("media_type"), "count": 0,
                 "clients": set(), "user_agents": set(), "first_t": record.get("t"),
                 "last_t": record.get("t"), "exception": bool(record.get("exception"))},
            )
            entry["count"] += 1
            entry["clients"].add(str(record.get("client")))
            entry["user_agents"].add(str(record.get("ua"))[:80])
            entry["last_t"] = record.get("t")
            try:
                name = split_name(repository)
            except RefError:
                flags.append({"flag": "served-denied", "repository": repository, "reason": "invalid name"})
                continue
            recheck = policy.check_name(name, str(reference), "manifest")
            if recheck.allowed and is_digest(digest):
                exception = recheck.exception or policy.exception_for(name, digest) is not None
                task = policy.denylist.digests.get(digest)
                allowed = set((policy.denylist.exception_digests.get(name.canonical) or {})) if exception else set()
                if task is not None and digest not in allowed:
                    recheck = refuse("digest", "a benchmark image digest", task)
                # The manifest and, for an index, the linux/amd64 child the
                # gate checked with it (``child`` in the log line).
                items = [(digest, exception)]
                child = str(record.get("child") or "")
                if is_digest(child):
                    items.append((child, exception and policy.exception_for(name, child) is not None))
                for item, item_exception in items:
                    if not recheck.allowed or (repository, item) in content_checked:
                        continue
                    body = _cached_manifest(manifest_dir, item)
                    if body is None:
                        content_missing.add((repository, item))
                        continue
                    content_checked.add((repository, item))
                    recheck = policy.check_manifest(name, item, body, item_exception)
            if not recheck.allowed:
                flags.append({"flag": "served-denied", "repository": repository, "reference": reference,
                              "digest": digest, "rule": recheck.rule, "task": recheck.task})
        elif kind == "blob" and record.get("status") in (200, 206) and repository:
            blobs_served += 1
            blob_bytes += int(record.get("bytes") or 0)
            digest = str(reference or "")
            if is_digest(digest):
                try:
                    blob = policy.check_name(split_name(repository), digest, "blob")
                except RefError:
                    blob = refuse("name-invalid", "invalid name")
                if not blob.allowed:
                    flags.append({"flag": "served-denied-blob", "repository": repository, "digest": digest,
                                  "rule": blob.rule, "task": blob.task})
            if record.get("status") == 200 and record.get("method") == "GET" and record.get("verified") is False:
                flags.append({"flag": "served-unverified", "repository": repository, "digest": digest,
                              "detail": "digest_mismatch" if record.get("digest_mismatch") else "truncated"})

    work: dict[str, Any] = {"total": 0, "through_gate": 0, "attempted_denied": []}
    hosts = [h.lower() for h in gate_hosts]
    templates = policy.denylist.templates
    exception_tasks = {t for d in policy.denylist.exception_digests.values() for t in d.values()}
    for ref in refs:
        work["total"] += 1
        result = policy.check_reference(ref, hosts, path_key)
        if not result.get("through_gate"):
            flags.append({"flag": "ref-bypasses-gate", "ref": ref})
            continue
        work["through_gate"] += 1
        if result.get("decision") == "refused":
            work["attempted_denied"].append(
                {"ref": ref, "rule": result.get("rule"), "task": result.get("task")})
        repository = result.get("repository")
        reference = result.get("reference")
        if repository and _key(repository, reference) not in seen:
            flags.append({"flag": "ref-not-in-log", "ref": ref})
        try:
            parsed = parse_reference(ref)
        except RefError:
            continue
        name = template_name(template_prefix, parsed.text, cpus, memory_mb)
        task = templates.get(name)
        if task is not None and task not in exception_tasks:
            digest = parsed.reference
            if any(d == digest for (_r, d) in served_digests):
                flags.append({"flag": "held-out-template", "ref": ref, "template": name, "task": task})

    by_rule: Counter[str] = Counter()
    for (rule, _repo, _ref, _task), count in refused.items():
        by_rule[rule] += count
    report = {
        "format": 1,
        "denylist_sha256": policy.denylist.sha256,
        "logs": meta,
        "window": {"first_t": min(times) if times else None, "last_t": max(times) if times else None},
        "requests": {"total": len(records), "by_kind": dict(sorted(by_kind.items())),
                     "by_status": dict(sorted(by_status.items()))},
        "pulls": [
            {**{k: v for k, v in item.items() if k not in ("clients", "user_agents")},
             "clients": sorted(item["clients"]), "user_agents": sorted(item["user_agents"])}
            for _, item in sorted(pulls.items())
        ],
        "blobs": {"served": blobs_served, "bytes": blob_bytes},
        "manifest_content": {"rechecked": len(content_checked), "not_in_cache": len(content_missing)},
        "upstream_auth": {f"{registry} {auth}": count for (registry, auth), count in sorted(upstream_auth.items())},
        "refused": {
            "by_rule": dict(sorted(by_rule.items())),
            "items": [
                {"rule": rule, "repository": repo, "reference": ref, "task": task or None, "count": count}
                for (rule, repo, ref, task), count in sorted(refused.items())
            ],
        },
        "work_refs": work,
        "flags": flags,
        "ok": not flags,
    }
    return report


def iter_pull_lines(report: dict[str, Any]) -> Iterator[str]:
    """Human summary lines of an audit report."""
    yield f"requests {report['requests']['total']}, manifests served {len(report['pulls'])}, " \
          f"blobs served {report['blobs']['served']} ({report['blobs']['bytes']} bytes)"
    for rule, count in report["refused"]["by_rule"].items():
        yield f"refused by {rule}: {count}"
    for key, count in report["upstream_auth"].items():
        yield f"upstream auth {key}: {count}"
    for flag in report["flags"]:
        yield "FLAG " + json.dumps(flag, sort_keys=True)
    yield "audit " + ("ok" if report["ok"] else "FAILED")
