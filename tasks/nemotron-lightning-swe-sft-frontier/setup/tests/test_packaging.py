"""Packaging and provenance checks for branch v2 (WP0).

Run from the task root: ``python -m pytest setup/tests/test_packaging.py``.
Every default test is offline and uses only the standard library and pytest.
Two opt in checks need more than that and are skipped unless asked for:

* ``D153_HARNESS_GIT=<local clone of RSI-Harness>`` compares the bundle with
  ``git archive`` of the pinned commit taken from that clone (git, no network).
* ``D153_PACKAGING_UV=1`` copies the bundle to a temporary directory, runs
  ``uv sync --extra daytona --extra e2b`` and ``rsi-harness --help`` there, and checks that no
  bundled file changed (uv; network unless the uv cache holds the packages).
"""

from __future__ import annotations

import ast
import fnmatch
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tomllib
from itertools import pairwise
from pathlib import Path

import pytest

TASK_ROOT = Path(__file__).resolve().parents[2]
REPO_ROOT = TASK_ROOT.parent
HARNESS = REPO_ROOT / "RSI-Harness"
HARNESS_V2 = REPO_ROOT / ".rsi" / "harness-v2.json"
GENERATED_PROVENANCE = REPO_ROOT / ".rsi" / "provenance.json"
HARNESS_PIN = TASK_ROOT / "tests" / "assets" / "harness-pin.json"
README = REPO_ROOT / "README.md"
V2_PLAN = REPO_ROOT / "V2_PLAN.md"

# Pinned values, kept here independently of the JSON files so that editing a
# JSON file alone cannot make the checks pass.
REPOSITORY = "https://github.com/OpenRSI-Foundation/RSI-Harness"
COMMIT = "ede1e7c52e56b1b8e92f0d782891ed1341d14407"
COMMIT_TIME = "2026-11-08T16:49:29Z"
GIT_TREE = "4df7607e2c5d61305f8a1d623732eab59e0006a5"
TREE_SHA256 = "2ceb18f790cfb97d661f3a86178c58caa933bd3ccfc8f6f050e8cdd312996e70"
FILE_COUNT = 778
EXECUTABLE_COUNT = 45
GIT_SUBTREES = {
    "docs": "8853f38853f60c543d589fb491a098ae87e32649",
    "logs": "9ad867cbf56f9543b50ba1212254e9525733086b",
    "sample_tasks": "356d54b4312c5b78cac5d7d67ddd479f15dfd38b",
    "scripts": "ac1e879d78d369ddedfbdb70de137ea5adb6f197",
    "src": "a23cb4d508bb2713b8d0ab1d4aadc86064b53553",
    "tests": "131a1e0517e808eff5bcb8ecdd72bcdebcb5066d",
}
CLIENT_PATH = "src/rsi_harness/integrations/sandbox_client.py"
CLIENT_SHA256 = "685593b02abdcf3a7eded3bfe15176ce9fd6dfabb6458ca352939456a3d615bc"
# sha256 of .rsi/provenance.json as generated on main (commit b5996b3).
GENERATED_PROVENANCE_SHA256 = (
    "4fd7515e9cbda510497fe2bc333a934179efc31df36fcffe506ce3b6c037398b"
)
# The bundle this one replaces: branch v2's pin, under the harness
# maintainers' agreement of 2026-10-03. V2_PLAN.md keeps naming it.
PREVIOUS_COMMIT = "6ff60aeb5adf220508750e2ff898020f3c71cc9d"
PREVIOUS_GIT_TREE = "fc3bc6875a70e25f4c10eb1c99a3e6bf226097f7"
# The bundle this one replaced on branch v3-rl (e9fae36), and the one before it: main's copy of pull request 15.
REPLACED_COMMIT = "e9fae368e67db1060152c0e6b111978f3d89e417"
REPLACED_GIT_TREE = "ab5c1865170f378c7e8bfeff1666b33a4404c093"
EARLIER_COMMIT = "b30cbe3585048dcb69f3ef6b1ea2defa9dce856f"
EARLIER_GIT_TREE = "aeb7be6b97d1971dd08f61fc848913d2fd4de3e4"
# The parents of COMMIT, the merge of harness pull request 53: main after pull request 51, and our E2B fix.
PARENTS = ("7cf77aea768949da98f6bebcb2212d8faa3faa29", "4551d3d5fb653ed6ce11ba1740d169f4fc070d08")


# Bundle walk, gitignore subset, tree hashes


def _ignore_rules(text: str):
    """Parse the patterns of a root .gitignore (the subset git documents)."""
    rules = []
    for raw in text.splitlines():
        line = raw.rstrip(" ")
        if not line or line.startswith("#"):
            continue
        negate = line.startswith("!")
        if negate:
            line = line[1:]
        dir_only = line.endswith("/")
        line = line.rstrip("/")
        anchored = "/" in line
        rules.append((negate, dir_only, anchored, line.lstrip("/")))
    return rules


def _glob_regex(pattern: str) -> re.Pattern:
    out, i = [], 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("/**", i) and i + 3 == len(pattern):
            out.append("/.*")
            i += 3
        elif pattern[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            out.append("[^/]")
            i += 1
        elif pattern[i] == "[":
            j = pattern.index("]", i + 1)
            out.append(pattern[i : j + 1])
            i = j + 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return re.compile("".join(out) + r"\Z")


def _ignored(rules, rel: str, is_dir: bool) -> bool:
    result = False
    for negate, dir_only, anchored, pattern in rules:
        if dir_only and not is_dir:
            continue
        if anchored:
            hit = _glob_regex(pattern).match(rel) is not None
        else:
            hit = fnmatch.fnmatchcase(rel.rsplit("/", 1)[-1], pattern)
        if hit:
            result = not negate
    return result


def bundle_files(root: Path):
    """Regular files of a bundle, minus paths its root .gitignore ignores.

    Returns sorted (path, mode, content) tuples. A path inside an ignored
    directory is ignored as in git. Symlinks and other non regular entries
    fail the walk: the pinned tree has none.
    """
    gitignore = root / ".gitignore"
    rules = _ignore_rules(gitignore.read_text()) if gitignore.is_file() else []
    found = []
    for dirpath, dirnames, filenames in os.walk(root):
        base = Path(dirpath).relative_to(root).as_posix()
        prefix = "" if base == "." else base + "/"
        kept = []
        for name in sorted(dirnames):
            rel = prefix + name
            if os.path.islink(os.path.join(dirpath, name)):
                raise AssertionError(f"symlink in bundle: {rel}")
            if name == ".git":
                raise AssertionError(f"git metadata in bundle: {rel}")
            if not _ignored(rules, rel, True):
                kept.append(name)
        dirnames[:] = kept
        for name in filenames:
            rel = prefix + name
            st = os.lstat(os.path.join(dirpath, name))
            if _ignored(rules, rel, False):
                continue
            if not stat.S_ISREG(st.st_mode):
                raise AssertionError(f"non regular entry in bundle: {rel}")
            mode = "100755" if st.st_mode & stat.S_IXUSR else "100644"
            found.append((rel, mode, Path(dirpath, name).read_bytes()))
    found.sort(key=lambda item: item[0].encode())
    return found


def tree_sha256(files) -> str:
    digest = hashlib.sha256()
    for rel, mode, data in files:
        line = f"{mode} {hashlib.sha256(data).hexdigest()} {rel}\n"
        digest.update(line.encode())
    return digest.hexdigest()


def _git_object(kind: str, data: bytes) -> str:
    return hashlib.sha1(b"%s %d\0" % (kind.encode(), len(data)) + data).hexdigest()


def git_trees(files) -> dict[str, str]:
    """Git tree ids of the bundle root ('') and of every directory."""
    root: dict = {}
    for rel, mode, data in files:
        node = root
        parts = rel.split("/")
        for part in parts[:-1]:
            node = node.setdefault(part, {})
        node[parts[-1]] = (mode, _git_object("blob", data))
    ids: dict[str, str] = {}

    def write(node: dict, path: str) -> str:
        entries = []
        for name, child in node.items():
            if isinstance(child, dict):
                sub = write(child, f"{path}/{name}" if path else name)
                entries.append((name + "/", b"40000", name, sub))
            else:
                entries.append((name, child[0].encode(), name, child[1]))
        entries.sort(key=lambda entry: entry[0].encode())
        body = b"".join(
            mode + b" " + name.encode() + b"\0" + bytes.fromhex(sha)
            for _, mode, name, sha in entries
        )
        ids[path] = _git_object("tree", body)
        return ids[path]

    write(root, "")
    return ids


@pytest.fixture(scope="module")
def bundle():
    assert HARNESS.is_dir(), f"missing bundle {HARNESS}"
    return bundle_files(HARNESS)


@pytest.fixture(scope="module")
def provenance():
    return json.loads(HARNESS_V2.read_text())


@pytest.fixture(scope="module")
def pin():
    return json.loads(HARNESS_PIN.read_text())


# Self tests of the hashing helpers


def test_git_tree_helper_matches_git_on_a_known_tree():
    # Ids written by `git add -A; git write-tree` (git 2.x) for this tree. It
    # exercises git's entry order, where a directory sorts as if its name
    # ended with '/': a-b-dir, a.b, a, a0, c.sh.
    files = [
        ("a/b.txt", "100644", b"hello\n"),
        ("c.sh", "100755", b"#!/bin/sh\n"),
        ("a.b", "100644", b"x"),
        ("a0", "100644", b"y"),
        ("a-b-dir/f", "100644", b"z"),
    ]
    assert _git_object("blob", b"hello\n") == "ce013625030ba8dba906f756967f9e9ca394464a"
    ids = git_trees(files)
    assert ids["a"] == "dd5a3627ad3d4a1eaa9b180972bab37891a5e101"
    assert ids["a-b-dir"] == "33e39f3603339efabe0762d50aec8edb031de64a"
    assert ids[""] == "907679662460282522953d9fed5e55d81e668b3d"


def test_gitignore_subset_follows_git_semantics():
    rules = _ignore_rules(
        ".venv/\n__pycache__/\n*.py[cod]\nlogs/*\n!logs/runs/\n!logs/runs/**\n"
        "docs/superpowers\n"
    )
    assert _ignored(rules, ".venv", True)
    assert _ignored(rules, "src/pkg/__pycache__", True)
    assert not _ignored(rules, "src/.venv", False)
    assert _ignored(rules, "src/x.pyc", False)
    assert not _ignored(rules, "src/x.py", False)
    assert _ignored(rules, "logs/other", True)
    assert _ignored(rules, "logs/file.txt", False)
    assert not _ignored(rules, "logs/runs", True)
    assert not _ignored(rules, "logs/runs/.gitkeep", False)
    assert not _ignored(rules, "logs/runs/abc/out.txt", False)
    assert _ignored(rules, "docs/superpowers", True)
    assert not _ignored(rules, "x/docs/superpowers", True)


def test_bundle_walk_skips_local_products(tmp_path):
    root = tmp_path / "bundle"
    (root / "src" / "__pycache__").mkdir(parents=True)
    (root / ".venv" / "bin").mkdir(parents=True)
    (root / ".gitignore").write_text(".venv/\n__pycache__/\n")
    (root / "src" / "m.py").write_text("x = 1\n")
    (root / "src" / "__pycache__" / "m.cpython-312.pyc").write_bytes(b"\0")
    (root / ".venv" / "bin" / "python").write_text("")
    names = [rel for rel, _, _ in bundle_files(root)]
    assert names == [".gitignore", "src/m.py"]


# Bundle identity


def test_bundle_tree_sha256_and_counts(bundle):
    assert len(bundle) == FILE_COUNT
    assert sum(mode == "100755" for _, mode, _ in bundle) == EXECUTABLE_COUNT
    assert tree_sha256(bundle) == TREE_SHA256


def test_bundle_git_tree_equals_pinned_commit_tree(bundle):
    ids = git_trees(bundle)
    assert ids[""] == GIT_TREE
    for name, tree in GIT_SUBTREES.items():
        assert ids[name] == tree, name
    top_dirs = {rel.split("/", 1)[0] for rel, _, _ in bundle if "/" in rel}
    assert top_dirs == set(GIT_SUBTREES)


def test_bundle_ships_the_sandbox_code(bundle):
    names = {rel for rel, _, _ in bundle}
    for rel in (
        CLIENT_PATH,
        "src/rsi_harness/runtime/sandbox_e2b.py",
        "src/rsi_harness/runtime/sandbox_daytona.py",
        "src/rsi_harness/runtime/sandbox_remote.py",
        "src/rsi_harness/runtime/sandbox_remote_ledger.py",
        "src/rsi_harness/runtime/sandbox_server.py",
        "src/rsi_harness/runtime/sandbox_lifecycle.py",
        "docs/sandbox-operator-guide.md",
        "uv.lock",
    ):
        assert rel in names, rel


def test_bundle_declares_e2b_and_daytona_extras_and_cli():
    meta = tomllib.loads((HARNESS / "pyproject.toml").read_text())
    extras = meta["project"]["optional-dependencies"]
    assert extras["e2b"][0] == "e2b==2.52.0"
    # The Daytona env backend (decision 2 of V3_PLAN.md), the same SDK pin
    # as the operator's AutoEnvScaling fork.
    assert extras["daytona"] == ["daytona==0.227.0"]
    assert meta["project"]["scripts"]["rsi-harness"] == "rsi_harness.cli:app"
    lock = (HARNESS / "uv.lock").read_text()
    assert 'name = "e2b"\nversion = "2.52.0"' in lock
    assert 'name = "daytona"\nversion = "0.227.0"' in lock


def test_bundle_has_the_daytona_stop_cleanup_ledger_and_capacity_refusal(bundle):
    """What the d153 docs rely on at this pin (harness pull request 40): a
    refused delete becomes a stop, the run's sandbox ledger beside the
    lease, and the typed capacity refusal of env_create."""
    contents = {rel: data.decode("utf-8", "replace") for rel, _, data in bundle if rel.endswith((".py", ".md"))}
    contracts = contents["src/rsi_harness/runtime/sandbox_contracts.py"]
    assert 'PROVIDER_CAPACITY = "provider_capacity"' in contracts
    assert "class ProviderCapacityError(InfrastructureError)" in contracts
    remote = contents["src/rsi_harness/runtime/sandbox_remote.py"]
    assert "def bind_ledger(" in remote and "except ProviderCapacityError" in remote
    daytona = contents["src/rsi_harness/runtime/sandbox_daytona.py"]
    assert "self._no_delete = True" in daytona and "await box.stop(" in daytona
    assert "def sandbox_ledger_path(" in contents["src/rsi_harness/runtime/sandbox_remote_ledger.py"]
    plugin = contents["src/rsi_harness/integrations/sandbox_harbor_env.py"]
    assert "_CAPACITY_WAIT_SEC = 900.0" in plugin
    assert "`write:sandboxes` alone works" in contents["docs/sandbox-operator-guide.md"]


def test_bundle_has_the_daytona_queue_timeout_setting(bundle):
    """Harness pull request 48 (the fix of issue 47), which the Daytona
    policy's queue_timeout = "off" relies on: the policy field with "auto"
    and "off", the client that sets no queue timeout under "off", and the
    guide's words for both."""
    contents = {rel: data.decode("utf-8", "replace") for rel, _, data in bundle if rel.endswith((".py", ".md"))}
    contracts = contents["src/rsi_harness/runtime/sandbox_contracts.py"]
    assert 'queue_timeout: Literal["auto", "off"] | Annotated[int, Field(strict=True, ge=1)]' in contracts
    daytona = contents["src/rsi_harness/runtime/sandbox_daytona.py"]
    assert "queue_timeout=settings.queue_timeout," in daytona
    assert 'else None\n            if queue_timeout == "off"' in daytona
    assert 'return {} if minutes is None else {"queue_timeout": minutes}' in daytona
    guide = contents["docs/sandbox-operator-guide.md"]
    assert '`"off"` never asks' in guide
    assert "Queue timeout is not enabled for" in guide


# Provenance files


def test_harness_v2_provenance_fields(provenance):
    assert provenance["schema"] == 1
    assert provenance["repository"] == REPOSITORY
    assert provenance["commit"] == COMMIT
    assert provenance["commit_time"] == COMMIT_TIME
    assert provenance["bundle"] == "RSI-Harness"
    assert provenance["modified"] is False
    assert provenance["git_tree"] == GIT_TREE
    assert provenance["git_subtrees"] == GIT_SUBTREES
    assert provenance["tree_sha256"] == TREE_SHA256
    assert provenance["file_count"] == FILE_COUNT
    assert provenance["executable_count"] == EXECUTABLE_COUNT
    assert provenance["previous_git_tree"] == PREVIOUS_GIT_TREE
    assert provenance["index_sync"] == "pending"
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", provenance["recorded"])
    rule = provenance["tree_sha256_rule"]
    for phrase in (
        "owner execute bit",
        ".gitignore",
        "UTF-8 bytes",
        "ended by a newline",
    ):
        assert phrase in rule
    # The maintainers merged pull request 53 as this commit but have not bundled it on main, so the
    # record says their agreement is pending and does not read their merges as one.
    agreement = provenance["maintainer_agreement"]
    assert set(agreement) == {"date", "date_basis", "status", "summary"}
    assert agreement["status"] == "pending"
    assert agreement["date"] is None
    assert agreement["date_basis"] == "UTC"
    assert "maintainer" in agreement["summary"]
    assert "Index" in agreement["summary"]
    assert "2026-10-03" in agreement["summary"]
    assert "pull request 48" in agreement["summary"]
    assert "pull request 15" in agreement["summary"]
    assert "not inferred" in agreement["summary"]
    assert "pull request 53" in agreement["summary"]
    assert PREVIOUS_COMMIT in provenance["previous_git_tree_note"]
    # The pins it replaces on this branch (e9fae36, and before it the maintainers' bundle of main).
    assert REPLACED_COMMIT in provenance["verification"]
    assert REPLACED_GIT_TREE in provenance["verification"]
    assert EARLIER_COMMIT in provenance["verification"]
    assert EARLIER_GIT_TREE in provenance["verification"]
    assert provenance["source"] == "git archive of the commit, extracted without any change"
    assert all(parent in provenance["verification"] for parent in PARENTS)
    assert "commit_note" not in provenance


def test_generated_provenance_is_unchanged():
    data = GENERATED_PROVENANCE.read_bytes()
    assert hashlib.sha256(data).hexdigest() == GENERATED_PROVENANCE_SHA256
    assert json.loads(data)["source"]["discussion_number"] == 153


def test_harness_pin(pin, bundle):
    contents = {rel: data for rel, _, data in bundle}
    assert pin["schema"] == 1
    assert pin["repository"] == REPOSITORY
    assert pin["commit"] == COMMIT
    assert pin["git_tree"] == GIT_TREE
    assert pin["tree_sha256"] == TREE_SHA256
    assert pin["files"] == {CLIENT_PATH: CLIENT_SHA256}
    assert hashlib.sha256(contents[CLIENT_PATH]).hexdigest() == CLIENT_SHA256
    # The injected name is the harness's own mapping (endpoint modules are
    # byte copies of the package sources beside sandbox_client.py).
    lifecycle = contents["src/rsi_harness/runtime/sandbox_lifecycle.py"].decode()
    mapping = None
    for node in ast.parse(lifecycle).body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "ENDPOINT_MODULES" for t in node.targets
        ):
            mapping = ast.literal_eval(node.value)
    assert mapping is not None
    assert pin["injected"] == {"rsi_sandbox_client.py": CLIENT_PATH}
    assert mapping["rsi_sandbox_client.py"] == Path(CLIENT_PATH).name


# Public wording

# sha256 digests of lowercase words and word pairs that must not appear in
# the public files of this package. The list is kept as digests so that this
# file does not contain the words either.
FORBIDDEN_ANYWHERE = {
    "9877f886f03e5e1c520003c8fbf3ce3e81cf2dd1dc4548c96cc475614cb3f87c",
    "ecc4873a1694eb0de0b33d68f0df091d6816127c1422266399700d02599a8628",
    "be379a30f1aa05d130468f4818fc077ccd2a8b9c972cf5dc901eed1be8587ab8",
    "321c488cf85e06899910dc4fd590888b394b98951d6e00ea65a67ed5dc91c1d6",
    "5d6478e5eb918cf49baa12b6075c71f06e46079c37bc732ce53b68a5c4669f1d",
    "d72bd483e685551c59d12b79216d029739a2f351926c813f2a93a1d91ae2b77c",
    "d2ea6e1a815b67e01364221bd6e451bc4794c088efadd5755ce67ccf7dfd6181",
    "6f62b818bc191f7b48a9ea30659c29c6a60053c5ffc5a86b57354d1163ab931a",
    "475f9fd3d326cd0903ef4242f177c2bbe871570885a853101e99d4e4daaa5be6",
    "1d326d129d33330df183e87d42ec7cab9d05deec530d2db640afa1d4072407f2",
    "1865e4f9be9639fc76d7d4da8ee25eaa7421f6837accb67516937e69469ea7e4",
    "e7a9e228e415a4dc70a91882a6d689dbcb9057ce66d3c2bdf3b3fcef941661e9",
    "7b8bd6c0abf53d22888beafc48830e1156907dd4ec7e6ea31e55a0dd6dc5a969",
    "fe672956d62c2de053986d1c1021b0787dde9cd3f16dd98c65aaba6ba705631b",
    "d334cbac4bb3f242dfe5e11a656333345ce05c8409bc347be201f2447e14b480",
    "0a5d17d3b19f82f8340d3977609aa9e86b4ad8b9bd71bd9eced9271f1d5b2e4a",
    "315542a7d26da46c33a37b5023828f04d3b68c352fc292870a480a0274d7bd56",
    "6c62f6c72eafe2784000c3901323dd16391e6bb5d6f773716fd37b2ca09a2a96",
    "8ee9938e4b960a50540f1ca9299facc5a5f342d0848b402c322fd14592e4bc32",
    "3d099d0f13df9d0bb4427a6ce99d61b988861761e286d6e34b17d6371b46b13f",
    "eb9e5c2a708dd6c4b57088c96553de8303cf431b5e42a0630625fa08d8dd6d6b",
    "2a82e52f9257715a3a4c1ea76d7bec6e8429301c40f12a69b6b9c257e91b93dd",
    "86572da69791cf41f87fad73ee98d6dde00d247f67ab8a1d1bd6bde96503b99f",
}
# Allowed inside code spans as part of technical identifiers, not in prose.
FORBIDDEN_IN_PROSE = {
    "8d4321d936320802386311d254c4af52951abb880b47fb077edf3d89c150b289",
}
ALLOWED_HOSTS = {
    "github.com",
    "huggingface.co",
    "pypi.org",
    "e2b.dev",
    "astral.sh",
    "archive.debian.org",
    "deb.debian.org",
}
HOST_RE = re.compile(
    r"(?<![\w.-])((?:[a-z0-9-]+\.)+(?:com|org|net|edu|gov|io|dev|ai|co|us|"
    r"cn|kr|internal|local|lan|corp|cluster|site|app))(?![\w-])",
    re.IGNORECASE,
)
IPV4_RE = re.compile(r"(?<![\d.])(\d{1,3}(?:\.\d{1,3}){3})(?![\d.])")
KEY_PATH_RE = re.compile(
    r"(~/|\$HOME/|/Users/|/home/|/private/|/root/|/gpfs|/lustre|/scratch|/mmfs|"
    r"\.ssh\b|id_rsa|id_ed25519|\.pem\b|PRIVATE KEY|\be2b_[0-9a-f]{16,}|\bsk-[A-Za-z0-9]{16,})"
)
DASH_RE = re.compile(
    r"[\u2012\u2013\u2014\u2015]|\s-{1,3}\s|\w--\w|\s-{1,2}$|^\s*-{1,2}\s"
)


def _strip_code(markdown: str) -> str:
    fence = re.compile(r"^```.*?^```[^\n]*$", re.MULTILINE | re.DOTALL)
    without_fences = fence.sub("", markdown)
    return re.sub(r"`[^`\n]*`", "", without_fences)


def _json_strings(value):
    if isinstance(value, dict):
        for key, item in value.items():
            yield key
            yield from _json_strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _json_strings(item)
    elif isinstance(value, str):
        yield value


def _digests(text: str) -> set[str]:
    words = re.findall(r"[a-z0-9]+", text.lower())
    grams = words + [f"{a} {b}" for a, b in pairwise(words)]
    return {hashlib.sha256(g.encode()).hexdigest() for g in grams}


def lint(text: str, prose: str) -> list[str]:
    """Problems in one public text; prose is the text without code."""
    problems = []
    if _digests(text) & FORBIDDEN_ANYWHERE:
        problems.append("contains a word on the deny list")
    if _digests(prose) & FORBIDDEN_IN_PROSE:
        problems.append("contains a word allowed only inside a code span")
    for host in HOST_RE.findall(text):
        if host.lower() not in ALLOWED_HOSTS:
            problems.append(f"host name {host}")
    for address in IPV4_RE.findall(text):
        if address not in ("127.0.0.1", "0.0.0.0"):
            problems.append(f"address {address}")
    for match in KEY_PATH_RE.findall(text):
        problems.append(f"path or key material {match}")
    for number, line in enumerate(prose.splitlines(), 1):
        if re.fullmatch(r"\s*\|?[\s|:-]*-{3,}[\s|:-]*", line) or re.fullmatch(
            r"\s*-{3,}\s*", line
        ):
            continue  # table separator or horizontal rule
        if DASH_RE.search(line):
            problems.append(
                f"dash punctuation or hyphen list marker, line {number}: {line.strip()[:80]}"
            )
    return problems


def test_lint_catches_what_it_should(monkeypatch):
    assert lint("ok text", "ok text") == []
    # The digest match works on single words and word pairs, any case.
    planted = {hashlib.sha256(w.encode()).hexdigest() for w in ("zqx", "foo bar")}
    monkeypatch.setattr(
        sys.modules[__name__], "FORBIDDEN_ANYWHERE", FORBIDDEN_ANYWHERE | planted
    )
    assert lint("a Zqx b", "")
    assert lint("so FOO\nbar", "")
    assert not lint("foobar zq x", "")
    monkeypatch.undo()
    assert lint("a \u2014 b", "a \u2014 b")
    assert lint("a - b", "a - b")
    assert lint("- item", "- item")
    assert lint("see host.example.edu", "see host.example.edu")
    assert lint("at 10.1.2.3", "at 10.1.2.3")
    assert lint("key in ~/.ssh/x", "key in ~/.ssh/x")
    monkeypatch.setattr(
        sys.modules[__name__],
        "FORBIDDEN_IN_PROSE",
        {hashlib.sha256(b"zqv").hexdigest()},
    )
    text = "model `zqv/X` here"
    assert lint(text, _strip_code(text)) == []
    assert lint("the zqv thing", "the zqv thing")
    monkeypatch.undo()
    table = "| a | b |\n|---|---|\n| 1 | 2 |"
    assert lint(table, table) == []
    assert (
        lint(
            "read-only and pass@1, x5, 2026-10-04",
            "read-only and pass@1, x5, 2026-10-04",
        )
        == []
    )


@pytest.mark.parametrize("path", [README, V2_PLAN], ids=lambda p: p.name)
def test_public_markdown_wording(path):
    text = path.read_text()
    assert lint(text, _strip_code(text)) == []


@pytest.mark.parametrize("path", [HARNESS_V2, HARNESS_PIN], ids=lambda p: p.name)
def test_public_json_wording(path):
    for value in _json_strings(json.loads(path.read_text())):
        assert lint(value, value) == [], value


def test_this_file_is_clean():
    text = Path(__file__).read_text()
    assert not _digests(text) & FORBIDDEN_ANYWHERE
    assert not re.search(r"[\u2012\u2013\u2014\u2015]", text)


def test_readme_describes_the_v2_architecture():
    text = README.read_text()
    for phrase in (
        "## Branch `v2`",
        "pinned reference evaluator code",
        "NeMo Evaluator `230c8411`",
        "four small wrappers",
        "450 non-mini SWE-bench Verified",
        "Terminal-Bench 2.1",
        COMMIT,
        "byte identical to `git archive`",
        ".rsi/harness-v2.json",
        "`.rsi/provenance.json` is unchanged",
        "uv sync --extra daytona",
        "V2_PLAN.md",
    ):
        assert phrase in text, phrase


def test_v2_plan_describes_the_v2_architecture():
    text = V2_PLAN.read_text()
    for phrase in (
        "The Judge runs the pinned reference evaluator code itself",
        "**Four small wrappers.**",
        "Sandbox manager selection",
        "Interceptor registration",
        "`solve`",
        "`verify`",
        "NeMo Evaluator `230c8411`",
        "OpenHands SDK 1.17.0",
        "Terminus 2",
        "SWE-bench Verified x5, Terminal-Bench 2.1 x8",
        "51.56",
        "24.58",
        "never with the 500 instance number",
        "## Disclosed differences from the reference setup",
        PREVIOUS_COMMIT,  # the v2 plan names branch v2's pin
        ".rsi/harness-v2.json",
    ):
        assert phrase in text, phrase
    # Mechanisms of earlier drafts that the final design dropped.
    for stale in (
        "subclass of the managed sandbox plugin",
        "token gateway",
        "Harbor 0.21.0",
        "OpenCode 1.18",
    ):
        assert stale not in text, stale


# Opt in checks


@pytest.mark.skipif(
    not os.environ.get("D153_HARNESS_GIT"),
    reason="set D153_HARNESS_GIT to a local RSI-Harness clone",
)
def test_bundle_equals_git_archive_both_ways(bundle, tmp_path):
    clone = os.environ["D153_HARNESS_GIT"]
    tree = subprocess.run(
        ["git", "-C", clone, "rev-parse", f"{COMMIT}^{{tree}}"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert tree == GIT_TREE
    archive = tmp_path / "archive.tar"
    subprocess.run(
        ["git", "-C", clone, "archive", "--format=tar", "-o", str(archive), COMMIT],
        check=True,
    )
    out = tmp_path / "archive"
    out.mkdir()
    with tarfile.open(archive) as tar:
        tar.extractall(out, filter="tar")
    upstream = bundle_files(out)
    ours = {rel: (mode, hashlib.sha256(data).hexdigest()) for rel, mode, data in bundle}
    theirs = {
        rel: (mode, hashlib.sha256(data).hexdigest()) for rel, mode, data in upstream
    }
    assert sorted(set(theirs) - set(ours)) == []  # nothing missing from the bundle
    assert sorted(set(ours) - set(theirs)) == []  # nothing extra in the bundle
    assert [rel for rel in ours if ours[rel] != theirs[rel]] == []
    assert tree_sha256(upstream) == TREE_SHA256
    assert git_trees(upstream)[""] == GIT_TREE


@pytest.mark.skipif(
    os.environ.get("D153_PACKAGING_UV") != "1",
    reason="set D153_PACKAGING_UV=1 to run uv sync in a temporary copy",
)
def test_uv_sync_daytona_and_e2b_and_cli_help_in_a_copy(bundle, tmp_path):
    """The operator's ``daytona`` extra (v3's backend, decision 2) and the
    ``e2b`` extra the M1 rig still uses (setup/m1/README.md)."""
    uv = shutil.which("uv")
    assert uv, "uv not on PATH"
    copy = tmp_path / "RSI-Harness"
    for rel, mode, data in bundle:
        target = copy / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        target.chmod(0o755 if mode == "100755" else 0o644)
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("VIRTUAL_ENV", "UV_PROJECT_ENVIRONMENT")
    }
    extras = ["--extra", "daytona", "--extra", "e2b"]
    subprocess.run([uv, "sync", *extras], cwd=copy, check=True, env=env)
    subprocess.run([uv, "sync", *extras, "--locked"], cwd=copy, check=True, env=env)
    python = copy / ".venv" / "bin" / "python"
    versions = subprocess.run(
        [
            str(python),
            "-c",
            "import importlib.metadata as m; print(m.version('daytona'), m.version('e2b'))",
        ],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.split()
    assert versions == ["0.227.0", "2.52.0"]
    shown = subprocess.run(
        [str(copy / ".venv" / "bin" / "rsi-harness"), "--help"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    for command in ("run", "recover", "cleanup", "sandbox"):
        assert command in shown
    after = bundle_files(copy)
    assert tree_sha256(after) == TREE_SHA256
    assert git_trees(after)[""] == GIT_TREE
