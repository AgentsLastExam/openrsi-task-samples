"""Refresh the bundled Harness and Skills in published task repositories.

Operator tool behind ``.github/workflows/task-bundle-refresh.yml``. For each
task repository it replaces ``RSI-Harness/`` with the OpenRSI-Index export,
the validator/runner Skill folders with this checkout's copies, and points
``.claude/skills`` at ``.agents/skills``. Run logs under
``RSI-Harness/logs/runs/``, the task, validation records, ``.rsi/`` and the
README are left alone.

A file whose blob never appeared in the upstream histories, written by
someone other than a sync identity, is a local patch: it is merged onto the
new version (base: the closest upstream version of that path). A clean merge
is kept; a conflict keeps the new version and leaves the pull request open.
"""
from __future__ import annotations

import argparse
import difflib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from automation.discussion_task.generated_tree import (
    BUNDLED_SKILLS,
    CLUSTER_BUNDLED_SKILLS,
    LEGACY_CLUSTER_BUNDLED_SKILLS,
)

HARNESS = "RSI-Harness"
SKILLS = ".agents/skills"
CLAUDE_LINK = ".claude/skills"
LINK_TARGET = "../.agents/skills"
RUN_LOGS = f"{HARNESS}/logs/runs/"
GITKEEP = f"{RUN_LOGS}.gitkeep"
LEGACY = dict(zip(LEGACY_CLUSTER_BUNDLED_SKILLS, CLUSTER_BUNDLED_SKILLS))
MANAGED_SKILLS = (*BUNDLED_SKILLS, *LEGACY_CLUSTER_BUNDLED_SKILLS)
TASK_REPOSITORY = re.compile(r".+-d[0-9]+\Z")
BRANCH_PREFIX = "rsi/bundle-refresh-"
# Generated caches are never kept, whoever committed them.
_CACHE = re.compile(r"(^|/)(\.venv|__pycache__|\.pytest_cache|\.ruff_cache|\.mypy_cache)(/|$)|\.py[co]\Z")


class RefreshError(RuntimeError):
    pass


def git(*args: str, cwd: Path, data: bytes | None = None) -> bytes:
    result = subprocess.run(
        ["git", *args], cwd=cwd, input=data, capture_output=True, check=False
    )
    if result.returncode != 0:
        raise RefreshError(
            f"git {' '.join(args[:3])} failed in {cwd.name}: "
            + result.stderr.decode("utf-8", "replace").strip()[:500]
        )
    return result.stdout


def _tree(root: Path, rev: str, *paths: str) -> dict[str, tuple[str, str]]:
    """Path -> (mode, blob) for the files at ``rev`` under ``paths``."""
    out = git("ls-tree", "-r", "-z", rev, "--", *paths, cwd=root)
    entries = {}
    for record in out.split(b"\0"):
        if not record:
            continue
        meta, path = record.split(b"\t", 1)
        mode, kind, blob = meta.decode().split()
        if kind == "blob":
            entries[path.decode()] = (mode, blob)
    return entries


def _blob(root: Path, blob: str) -> bytes:
    return git("cat-file", "blob", blob, cwd=root)


def _managed(path: str) -> bool:
    if path == CLAUDE_LINK or path.startswith(CLAUDE_LINK + "/"):
        return True
    if path.startswith(HARNESS + "/"):
        return path == GITKEEP or not path.startswith(RUN_LOGS)
    return any(path.startswith(f"{SKILLS}/{name}/") for name in MANAGED_SKILLS)


def _target(path: str) -> str:
    """Where a current file lives in the refreshed tree (legacy Skill names move)."""
    for old, new in LEGACY.items():
        if path.startswith(f"{SKILLS}/{old}/"):
            return f"{SKILLS}/{new}/" + path[len(f"{SKILLS}/{old}/"):]
    return path


@dataclass(frozen=True)
class Source:
    """A file of the new bundle: its content comes from ``root``."""

    root: Path
    mode: str
    blob: str


def bundle(index: Path, skills: Path) -> dict[str, Source]:
    """The refreshed managed files, keyed by task-repository path."""
    files = {}
    for path, (mode, blob) in _tree(index, "HEAD", HARNESS).items():
        if _CACHE.search(path) or (path.startswith(RUN_LOGS) and path != GITKEEP):
            continue
        files[path] = Source(index, mode, blob)
    if GITKEEP not in files or f"{HARNESS}/pyproject.toml" not in files:
        raise RefreshError("the Index checkout has no complete RSI-Harness")
    for name in BUNDLED_SKILLS:
        found = _tree(skills, "HEAD", f"{SKILLS}/{name}")
        if f"{SKILLS}/{name}/SKILL.md" not in found:
            raise RefreshError(f"the Skills checkout lacks {name}")
        files.update({path: Source(skills, *entry) for path, entry in found.items()})
    return files


class Upstream:
    """The blobs each path ever had in the upstream histories."""

    def __init__(self, index: Path, skills: Path, harness: Path | None) -> None:
        self.index, self.skills, self.harness = index, skills, harness
        self._paths: dict[Path, dict[str, set[str]]] = {}
        for repo in (index, skills, harness):
            if repo is None:
                continue
            paths: dict[str, set[str]] = {}
            # -m: also what merge commits wrote; no rename pairing.
            out = git("log", "--all", "-m", "--raw", "--no-abbrev", "--no-renames", "--format=", cwd=repo)
            for line in out.decode("utf-8", "replace").splitlines():
                if line.startswith(":"):
                    meta, name = line.split("\t", 1)
                    blob = meta.split()[3]
                    if blob != "0" * 40:
                        paths.setdefault(name, set()).add(blob)
            self._paths[repo] = paths

    def _locations(self, path: str) -> list[tuple[Path, str]]:
        if path.startswith(HARNESS + "/"):
            found = [(self.index, path)]
            if self.harness:
                found.append((self.harness, path[len(HARNESS) + 1:]))
            return found
        names = [path]
        for old, new in LEGACY.items():
            for a, b in ((old, new), (new, old)):
                if path.startswith(f"{SKILLS}/{a}/"):
                    names.append(f"{SKILLS}/{b}/" + path[len(f"{SKILLS}/{a}/"):])
        return [(self.skills, name) for name in names]

    def known(self, path: str) -> set[str]:
        """Every blob upstream ever had at ``path`` (legacy Skill names included)."""
        return {blob for repo, name in self._locations(path) for blob in self._paths[repo].get(name, ())}

    def at(self, index: str, skills: str, path: str) -> bytes | None:
        """``path`` as the refresh that installed Index ``index`` and Skills ``skills`` wrote it."""
        repo, rev = (self.index, index) if path.startswith(HARNESS + "/") else (self.skills, skills)
        try:
            return git("show", f"{rev}:{path}", cwd=repo)
        except RefreshError:
            return None

    def closest(self, path: str, ours: bytes, exclude: bytes | None) -> bytes | None:
        best, score = None, -1.0
        mine = ours.decode("utf-8", "replace").splitlines()
        for repo, name in self._locations(path):
            for blob in self._paths[repo].get(name, ()):
                version = _blob(repo, blob)
                if version == exclude:
                    continue
                ratio = difflib.SequenceMatcher(
                    None, mine, version.decode("utf-8", "replace").splitlines(), autojunk=False
                ).ratio()
                if ratio > score:
                    best, score = version, ratio
        return best


@dataclass
class Patch:
    path: str
    status: str  # merged | already_included | kept_local_file | conflict
    commits: list[str] = field(default_factory=list)
    names: list[str] = field(default_factory=list)
    authors: list[str] = field(default_factory=list)  # GitHub logins, where known
    reason: str = ""


@dataclass
class Result:
    repository: str
    status: str  # updated | up_to_date | conflict | skipped | not_started | error
    changed_files: int = 0
    patches: list[Patch] = field(default_factory=list)
    replaced_sync_edits: list[str] = field(default_factory=list)
    mentions: list[str] = field(default_factory=list)
    pull_request: str | None = None
    merged: bool = False
    detail: str = ""


# A refresh commit records what it installed; that version is the next merge base.
REFRESH_SOURCES = "RSI-Harness from OpenRSI-Index {index}; Skills from RSI-Skills {skills}."
_REFRESH_SOURCES = re.compile(
    r"RSI-Harness from OpenRSI-Index ([0-9a-f]{40}); Skills from RSI-Skills ([0-9a-f]{40})\."
)


def _history(root: Path, path: str) -> list[tuple[str, str, str, str]]:
    """(commit, email, name, message) of the commits that touched ``path``, newest first."""
    out = git("log", "--format=%H%x1f%ae%x1f%an%x1f%B%x1e", "HEAD", "--", path, cwd=root).decode()
    return [tuple(item.strip("\n").split("\x1f", 3)) for item in out.split("\x1e") if item.strip()]


def _blob_at(root: Path, commit: str, path: str) -> str | None:
    try:
        return git("rev-parse", f"{commit}:{path}", cwd=root).decode().strip()
    except RefreshError:  # deleted in that commit
        return None


def _base(root: Path, path: str, target: str, upstream: Upstream, ours: bytes,
          theirs: bytes | None) -> bytes | None:
    """The upstream version a local patch was made on: what the last refresh
    installed, or the newest upstream version in this repository's history,
    else the closest other upstream version."""
    known = upstream.known(path)
    for commit, _, _, message in _history(root, path):
        recorded = _REFRESH_SOURCES.search(message)
        if recorded:
            installed = upstream.at(recorded.group(1), recorded.group(2), target)
            if installed is not None:
                return installed
        blob = _blob_at(root, commit, path)
        if blob in known:
            return _blob(root, blob)
    return upstream.closest(path, ours, theirs)


def _local_authors(root: Path, path: str, known: set[str], sync: set[str]) -> list[tuple[str, str, str]]:
    """(commit, email, name) of non-sync commits that wrote a non-upstream version of ``path``."""
    found = []
    for commit, email, name, _ in _history(root, path):
        blob = _blob_at(root, commit, path)
        if blob is not None and blob not in known and email.lower() not in sync:
            found.append((commit, email, name))
    return found


def _patch(target: str, local: list[tuple[str, str, str]], status: str = "", reason: str = "") -> Patch:
    return Patch(target, status, sorted({c for c, _, _ in local}), sorted({n for _, _, n in local}), reason=reason)


def _merge(ours: bytes, base: bytes, theirs: bytes) -> tuple[bytes, bool]:
    with tempfile.TemporaryDirectory() as tmp:
        names = []
        for label, content in (("ours", ours), ("base", base), ("theirs", theirs)):
            target = Path(tmp) / label
            target.write_bytes(content)
            names.append(str(target))
        result = subprocess.run(["git", "merge-file", "-p", *names], capture_output=True, check=False)
    if result.returncode < 0 or result.returncode > 127:
        raise RefreshError("git merge-file failed")
    return result.stdout, result.returncode == 0


def _compiles(source: bytes, path: str) -> bool:
    try:
        compile(source, path, "exec", dont_inherit=True)
    except (SyntaxError, ValueError):
        return False
    return True


def _deleted_here(root: Path, present: set[str], files: dict[str, Source], sync: set[str]) -> list[Patch]:
    """Bundle files a contributor deleted: restoring them is reported as a conflict."""
    out = git("log", "--diff-filter=D", "--no-renames", "--name-only", "--format=%x1e%H%x1f%ae%x1f%an",
              "HEAD", "--", HARNESS, SKILLS, cwd=root).decode()
    newest: dict[str, tuple[str, str, str]] = {}
    for item in out.split("\x1e"):
        if not item.strip():
            continue
        header, *names = item.strip("\n").split("\n")
        commit, email, name = header.split("\x1f")
        for deleted in filter(None, names):
            newest.setdefault(_target(deleted), (commit, email, name))
    patches = []
    for target, (commit, email, name) in sorted(newest.items()):
        if target in files and target not in present and email.lower() not in sync:
            patches.append(_patch(target, [(commit, email, name)], "conflict",
                                  "deleted in this repository; the new version restores it"))
    return patches


def refresh(root: Path, files: dict[str, Source], upstream: Upstream, sync: set[str]) -> Result:
    """Rewrite the managed paths of the checkout at ``root``; leave the commit to the caller."""
    result = Result(root.name, "up_to_date")
    tree = _tree(root, "HEAD")
    current = {path: entry for path, entry in tree.items() if _managed(path)}
    new: dict[str, tuple[str, bytes]] = {
        path: (source.mode, _blob(source.root, source.blob)) for path, source in files.items()
    }
    for path, (mode, blob) in sorted(current.items()):
        if path == CLAUDE_LINK or _CACHE.search(path):
            continue
        if path.startswith(CLAUDE_LINK + "/"):
            # A real .claude/skills directory becomes the link to .agents/skills:
            # a copy of a Skill there is dropped, anything else is reported.
            mirror = SKILLS + path[len(CLAUDE_LINK):]
            if blob in upstream.known(mirror) or tree.get(mirror, ("", ""))[1] == blob:
                continue
            local = _local_authors(root, path, upstream.known(mirror), sync)
            if local:
                result.patches.append(_patch(path, local, "conflict",
                                             "only in .claude/skills, which now links to .agents/skills"))
            else:
                result.replaced_sync_edits.append(path)
            continue
        target = _target(path)
        known = upstream.known(path)
        if blob in known or (target in files and files[target].blob == blob):
            continue
        local = _local_authors(root, path, known, sync)
        if not local:
            result.replaced_sync_edits.append(path)
            continue
        patch = _patch(target, local)
        ours = _blob(root, blob)
        theirs = new.get(target)
        base = _base(root, path, target, upstream, ours, theirs[1] if theirs else None)
        if theirs is None and base is None:
            patch.status, patch.reason = "kept_local_file", "file added in this repository"
            new[target] = (mode, ours)
        elif theirs is None:
            patch.status, patch.reason = "conflict", "the new version removes this file"
        elif base is None:
            patch.status, patch.reason = "conflict", "added here and in the new version"
        else:
            merged, clean = _merge(ours, base, theirs[1])
            if not clean:
                patch.status, patch.reason = "conflict", "the change overlaps the new version"
            elif merged == theirs[1]:
                patch.status = "already_included"
            elif target.endswith(".py") and not _compiles(merged, target):
                patch.status, patch.reason = "conflict", "the merged file does not compile"
            else:
                patch.status = "merged"
                new[target] = (theirs[0], merged)
        result.patches.append(patch)
    result.patches += _deleted_here(root, {_target(p) for p in current}, files, sync)
    _write(root, current, new)
    # -f: a task repository's .gitignore must not drop bundle files.
    git("add", "-A", "-f", "--", HARNESS, SKILLS, ".claude", cwd=root)
    staged = git("diff", "--cached", "--name-only", "-z", cwd=root).split(b"\0")
    result.changed_files = len([name for name in staged if name])
    if any(p.status == "conflict" for p in result.patches):
        result.status = "conflict"
    elif result.changed_files:
        result.status = "updated"
    return result


def _write(root: Path, current: dict[str, tuple[str, str]], new: dict[str, tuple[str, bytes]]) -> None:
    for path in current:
        target = root / path
        if target.is_symlink() or target.is_file():
            target.unlink()
    claude = root / CLAUDE_LINK
    if claude.is_symlink() or claude.is_file():
        claude.unlink()
    elif claude.is_dir():
        shutil.rmtree(claude)
    for directory in [root / HARNESS, *(root / SKILLS / name for name in MANAGED_SKILLS)]:
        _prune_empty(directory)
    for path, (mode, content) in new.items():
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        if mode == "120000":
            os.symlink(content.decode(), target)
            continue
        target.write_bytes(content)
        target.chmod(0o755 if mode == "100755" else 0o644)
    claude.parent.mkdir(exist_ok=True)
    os.symlink(LINK_TARGET, claude)


def _prune_empty(directory: Path) -> None:
    if not directory.is_dir() or directory.is_symlink():
        return
    for child in sorted(directory.rglob("*"), key=lambda p: len(p.parts), reverse=True):
        if child.is_dir() and not child.is_symlink() and not any(child.iterdir()):
            child.rmdir()
    if not any(directory.iterdir()):
        directory.rmdir()


# GitHub side: everything below runs only with --apply, through `gh`.

def gh(*args: str, data: str | None = None) -> str:
    result = subprocess.run(["gh", *args], input=data, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        raise RefreshError(f"gh {' '.join(args[:2])} failed: {result.stderr.strip()[:500]}")
    return result.stdout


def task_repositories(org: str, names: list[str], exclude_prefixes: list[str],
                      exclude_discussions: set[str] = frozenset()) -> list[str]:
    listed = json.loads(gh("repo", "list", org, "--limit", "1000", "--json", "name,isArchived"))
    available = {item["name"] for item in listed if not item["isArchived"]}
    chosen = names or sorted(name for name in available if TASK_REPOSITORY.fullmatch(name))
    missing = [name for name in chosen if name not in available]
    if missing:
        raise RefreshError(f"not found or archived: {', '.join(missing)}")
    return [name for name in chosen
            if not any(name.startswith(p) for p in exclude_prefixes)
            and name.rsplit("-d", 1)[-1] not in exclude_discussions]


def clone(org: str, name: str, work: Path) -> Path:
    root = work / name
    if root.exists():
        shutil.rmtree(root)
    git("clone", "-q", "--filter=blob:none", "--no-checkout", f"https://github.com/{org}/{name}.git", str(root), cwd=work)
    git("sparse-checkout", "set", HARNESS, ".agents", ".claude", ".rsi", cwd=root)
    git("checkout", "-q", cwd=root)
    return root


def discussion_author(org: str, name: str) -> str | None:
    """The author of Discussion N for a repository named ``*-dN``, from its State."""
    number = name.rsplit("-d", 1)[1]
    try:
        state = json.loads(gh("api", f"repos/{org}/RSI-Task-State/contents/state.json?ref=discussion/{number}",
                              "-H", "Accept: application/vnd.github.raw"))
        # The id survives a login rename.
        return gh("api", f"user/{state['source']['author_id']}", "--jq", ".login").strip() or None
    except (RefreshError, KeyError, TypeError, ValueError):
        return None


def mentions(org: str, name: str, exclude: set[str]) -> list[str]:
    author = discussion_author(org, name)
    return [author] if author and not author.endswith("[bot]") and author.lower() not in exclude else []


def commit_logins(org: str, name: str, commits: list[str]) -> list[str]:
    logins = set()
    for commit in commits:
        login = gh("api", f"repos/{org}/{name}/commits/{commit}", "--jq", ".author.login // empty").strip()
        if login:
            logins.add(login)
    return sorted(logins)


def pr_body(result: Result, versions: dict[str, str]) -> str:
    if result.status == "conflict":
        opening = ("This automated update is not merged yet: some of your local changes below overlap "
                   "the new version. Please port them on this branch, then merge the pull request.")
    elif result.patches:
        opening = ("This automated update has already been merged. Your local changes below were kept on "
                   "top of the new version; please check that they still work as you intended.")
    else:
        opening = "This automated update has already been merged. Nothing is needed from you."
    lines = [
        opening,
        "",
        f"- `RSI-Harness/` now matches OpenRSI-Index `{versions['index'][:7]}`.",
        "- `.agents/skills/` has the four bundled validator/runner skills: "
        "`harbor-task-validator` and `rsi-task-runner` for Linux Docker and macOS, "
        "`cluster-harbor-task-validator` and `cluster-rsi-task-runner` for LSF, Slurm, "
        "Kubernetes, PBS Pro and PJM where supported by the bundled Harness "
        "(including a single-node allocation). Old `multi-node-*` names are renamed.",
        "- `.claude/skills` points at `.agents/skills`, so Claude Code and Codex see the same Skills.",
        "",
        "The task, `validation/`, `logs/`, run logs under `RSI-Harness/logs/runs/`, `.rsi/` and the "
        "README are unchanged. **No extra validation or rerun is needed:** existing validation and "
        "results stay valid. If a run is in progress, finish or resume it from your current checkout "
        "before pulling.",
    ]
    if result.patches:
        lines += ["", "### Local changes", ""]
        # Conflicts first: they are what the author has to act on.
        for patch in sorted(result.patches, key=lambda p: p.status != "conflict"):
            who = " ".join(f"@{login}" for login in patch.authors) or ", ".join(patch.names)
            text = {
                "merged": "kept: merged onto the new version",
                "already_included": "already included in the new version",
                "kept_local_file": "kept as it was",
                "conflict": f"**not applied** ({patch.reason}); please port it",
            }[patch.status]
            commits = ", ".join(commit[:7] for commit in patch.commits[:5])
            lines.append(f"- `{patch.path}`: {text}. From {commits}{' by ' + who if who else ''}.")
    if result.replaced_sync_edits:
        lines += ["", "### Earlier sync edits replaced", "",
                  "These files differed from upstream only through earlier automated or operator syncs:", ""]
        lines += [f"- `{path}`" for path in result.replaced_sync_edits]
    if result.mentions:
        lines += ["", "cc " + " ".join(f"@{login}" for login in result.mentions)]
    return "\n".join(lines) + "\n"


TITLE = "Update the bundled Harness and Skills"


def _open_refresh_prs(org: str, name: str) -> list[dict]:
    listed = json.loads(gh("pr", "list", "-R", f"{org}/{name}", "--state", "open", "--limit", "100",
                           "--json", "number,url,headRefName"))
    return [pr for pr in listed if pr["headRefName"].startswith(BRANCH_PREFIX)]


def close_superseded(org: str, name: str, keep: str | None, note: str) -> None:
    for pr in _open_refresh_prs(org, name):
        if pr["headRefName"] != keep:
            gh("pr", "close", str(pr["number"]), "-R", f"{org}/{name}", "--delete-branch", "--comment", note)


def publish(org: str, root: Path, result: Result, versions: dict[str, str], merge: bool) -> None:
    name = root.name
    branch = f"{BRANCH_PREFIX}{versions['index'][:7]}-{versions['skills'][:7]}"
    sources = REFRESH_SOURCES.format(**versions)
    base = git("symbolic-ref", "--short", "refs/remotes/origin/HEAD", cwd=root).decode().strip().split("/", 1)[1]
    remote = git("ls-remote", "origin", f"refs/heads/{branch}", cwd=root).decode().split()
    if remote:
        # Never overwrite what a contributor pushed to a refresh branch (e.g. a port).
        git("fetch", "-q", "origin", f"+refs/heads/{branch}:refs/remotes/origin/{branch}", cwd=root)
        me = git("config", "user.email", cwd=root).decode().strip()
        others = {e for e in git("log", "--format=%ae", f"origin/{base}..origin/{branch}", cwd=root).decode().split()
                  if e != me}
        if others:
            result.detail = f"{branch} has commits by others; left as it is"
            existing = [pr for pr in _open_refresh_prs(org, name) if pr["headRefName"] == branch]
            result.pull_request = existing[0]["url"] if existing else None
            return
    git("checkout", "-q", "-B", branch, cwd=root)
    git("commit", "-q", "-m", TITLE, "-m", sources, "-m",
        "Only RSI-Harness/ and the validator/runner Skills changed; existing validation and results stay valid.",
        cwd=root)
    lease = f"--force-with-lease=refs/heads/{branch}:{remote[0] if remote else ''}"
    git("push", "-q", lease, "origin", f"HEAD:refs/heads/{branch}", cwd=root)
    existing = [pr for pr in _open_refresh_prs(org, name) if pr["headRefName"] == branch]
    body = pr_body(result, versions)
    if existing:
        result.pull_request = existing[0]["url"]
        gh("pr", "edit", result.pull_request, "--body-file", "-", data=body)
    else:
        result.pull_request = gh("pr", "create", "-R", f"{org}/{name}", "--base", base, "--head", branch,
                                 "--title", TITLE, "--body-file", "-", data=body).strip()
    close_superseded(org, name, branch, f"Superseded by {result.pull_request}.")
    if merge and result.status == "updated":
        number = result.pull_request.rstrip("/").rsplit("/", 1)[1]
        # The squash commit keeps the recorded sources: the next refresh merges from them.
        _merge_pull_request(org, name, number, "-f", "merge_method=squash",
                            "-f", f"commit_title={TITLE} (#{number})", "-f", f"commit_message={sources}")
        gh("api", "-X", "DELETE", f"repos/{org}/{name}/git/refs/heads/{branch}")
        result.merged = True


# Right after a pull request is opened, GitHub may still be computing whether it
# can merge and answers 405 "Base branch was modified" although the base did not move.
MERGE_RETRY_SECONDS = (5, 10, 20, 40)


def _merge_pull_request(org: str, name: str, number: str, *fields: str) -> None:
    for delay in (*MERGE_RETRY_SECONDS, None):
        try:
            gh("api", "-X", "PUT", f"repos/{org}/{name}/pulls/{number}/merge", *fields)
            return
        except RefreshError as error:
            if delay is None or "HTTP 405" not in str(error):
                raise
        time.sleep(delay)


def summary(report: dict) -> str:
    """Markdown for the Actions run summary."""
    results = report["results"]
    counts: dict[str, int] = {}
    for item in results:
        counts[item["status"]] = counts.get(item["status"], 0) + 1
    mode = "applied" if report["applied"] else "dry run"
    lines = [
        f"## Task bundle refresh ({mode})", "",
        f"Index `{report['versions']['index']}`, Skills `{report['versions']['skills']}`.", "",
        ", ".join(f"{status}: {count}" for status, count in sorted(counts.items())), "",
        "| Repository | Status | Files | Local changes | Pull request |",
        "| --- | --- | --- | --- | --- |",
    ]
    for item in results:
        patches = ", ".join([f"{p['status']} `{p['path']}`" for p in item["patches"]]
                            + [f"sync edit replaced `{path}`" for path in item["replaced_sync_edits"]])
        patches = "; ".join(filter(None, [patches, item["detail"]]))
        pr = item["pull_request"] or ""
        if item["merged"]:
            pr += " (merged)"
        lines.append(f"| {item['repository']} | {item['status']} | {item['changed_files']} | {patches} | {pr} |")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--index", type=Path, required=True, help="OpenRSI-Index checkout (full history)")
    parser.add_argument("--skills", type=Path, required=True, help="RSI-Skills checkout (full history)")
    parser.add_argument("--harness-history", type=Path, help="standalone RSI-Harness clone, for patch detection")
    parser.add_argument("--work", type=Path, required=True)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--summary", type=Path, help="also write a Markdown summary here")
    parser.add_argument("--org", default="OpenRSI-Foundation")
    parser.add_argument("--repositories", default="", help="comma-separated names; default all task repositories")
    parser.add_argument("--exclude-prefix", action="append", default=[])
    parser.add_argument("--exclude-discussion", action="append", default=[], help="skip every *-dN repository")
    parser.add_argument("--sync-author", action="append", default=[], help="email whose edits are not local patches")
    parser.add_argument("--exclude-mention", action="append", default=[])
    parser.add_argument("--apply", action="store_true", help="push, open pull requests (default: dry run)")
    parser.add_argument("--merge", action="store_true", help="with --apply, merge pull requests without conflicts")
    parser.add_argument("--time-limit", type=float, default=0, help="seconds; later repositories are not started")
    args = parser.parse_args(argv)
    args.work.mkdir(parents=True, exist_ok=True)
    versions = {
        "index": git("rev-parse", "HEAD", cwd=args.index).decode().strip(),
        "skills": git("rev-parse", "HEAD", cwd=args.skills).decode().strip(),
    }
    files = bundle(args.index, args.skills)
    upstream = Upstream(args.index, args.skills, args.harness_history)
    sync = {email.lower() for email in args.sync_author}
    exclude = {login.lower() for login in args.exclude_mention}
    names = [n.strip() for n in args.repositories.split(",") if n.strip()]
    results = []
    started = time.monotonic()
    for name in task_repositories(args.org, names, args.exclude_prefix, set(args.exclude_discussion)):
        if args.time_limit and time.monotonic() - started > args.time_limit:
            results.append(Result(name, "not_started", detail="time limit; run again"))
            continue
        result = None
        try:
            root = clone(args.org, name, args.work)
            if not (root / ".rsi/provenance.json").is_file():
                results.append(Result(name, "skipped", detail="no .rsi/provenance.json"))
                continue
            result = refresh(root, files, upstream, sync)
            if result.status == "up_to_date" and args.apply:
                close_superseded(args.org, name, None, "This repository already has the current bundle.")
            if result.status != "up_to_date":
                result.mentions = mentions(args.org, name, exclude)
                for patch in result.patches:
                    patch.authors = commit_logins(args.org, name, patch.commits)
                if args.apply:
                    publish(args.org, root, result, versions, args.merge)
        except Exception as error:  # one repository never stops the others
            detail = f"{type(error).__name__}: {error}"
            if result is None:
                result = Result(name, "error", detail=detail)
            else:  # keep what was already done, such as an opened pull request
                result.status, result.detail = "error", detail
        results.append(result)
        print(f"{name}: {result.status} {result.changed_files} files {result.pull_request or ''}", flush=True)
    report = {"versions": versions, "applied": args.apply, "results": [asdict(r) for r in results]}
    args.report.write_text(json.dumps(report, indent=2) + "\n")
    if args.summary:
        with args.summary.open("a") as stream:
            stream.write(summary(report))
    return 1 if any(r.status == "error" for r in results) else 0


if __name__ == "__main__":
    sys.exit(main())
