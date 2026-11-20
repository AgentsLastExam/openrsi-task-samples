from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from automation import bundle_refresh as br

SYNC = "worker@example.invalid"
SKILL_NAMES = br.BUNDLED_SKILLS


def run(root: Path, *args: str, email: str = SYNC, name: str = "Worker") -> str:
    env = dict(os.environ, GIT_AUTHOR_NAME=name, GIT_AUTHOR_EMAIL=email,
               GIT_COMMITTER_NAME=name, GIT_COMMITTER_EMAIL=email)
    return subprocess.run(["git", *args], cwd=root, env=env, check=True,
                          capture_output=True, text=True).stdout


def write(root: Path, files: dict[str, str]) -> None:
    for path, text in files.items():
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)


def commit(root: Path, files: dict[str, str], message: str, **who: str) -> None:
    write(root, files)
    run(root, "add", "-A")
    run(root, "commit", "-q", "-m", message, **who)


def repo(path: Path) -> Path:
    path.mkdir()
    run(path, "init", "-q", "-b", "main")
    return path


LINES = "".join(f"x{i} = {i}\n" for i in range(1, 21))
OLD_ENGINE = LINES
NEW_ENGINE = LINES.replace("x18 = 18\n", "x18 = 180\n")
OLD_CLI = "def main():\n    return 1\n"
NEW_CLI = "def main():\n    return 2\n"


def harness(engine: str, cli: str) -> dict[str, str]:
    return {
        "RSI-Harness/pyproject.toml": "[project]\n",
        "RSI-Harness/logs/runs/.gitkeep": "",
        "RSI-Harness/src/engine.py": engine,
        "RSI-Harness/src/cli.py": cli,
    }


def skills(version: str, cluster: tuple[str, str]) -> dict[str, str]:
    names = (*SKILL_NAMES[:2], *cluster)
    return {f".agents/skills/{name}/SKILL.md": f"# {name} {version}\n" for name in names}


@pytest.fixture
def sources(tmp_path: Path):
    index = repo(tmp_path / "index")
    commit(index, harness(OLD_ENGINE, OLD_CLI), "old Harness")
    commit(index, {**harness(NEW_ENGINE, NEW_CLI), "RSI-Harness/src/new.py": "NEW = 1\n"}, "new Harness")
    (index / "RSI-Harness/logs/runs/abc").mkdir()
    skill_repo = repo(tmp_path / "skills")
    commit(skill_repo, skills("v1", br.LEGACY_CLUSTER_BUNDLED_SKILLS), "old Skills")
    run(skill_repo, "rm", "-r", "-q", ".agents")
    commit(skill_repo, skills("v2", br.CLUSTER_BUNDLED_SKILLS), "new Skills")
    files = br.bundle(index, skill_repo)
    upstream = br.Upstream(index, skill_repo, None)
    return tmp_path, files, upstream


def task(tmp_path: Path, extra: dict[str, str] | None = None) -> Path:
    root = repo(tmp_path / "task-d1")
    commit(root, {
        **harness(OLD_ENGINE, OLD_CLI),
        **skills("v1", br.LEGACY_CLUSTER_BUNDLED_SKILLS),
        ".rsi/provenance.json": "{}\n",
        "README.md": "# task\n",
        "task/task.toml": "[task]\n",
        **(extra or {}),
    }, "generated")
    return root


def test_unpatched_repository_gets_the_new_bundle_and_keeps_its_records(sources):
    tmp_path, files, upstream = sources
    root = task(tmp_path, {"RSI-Harness/logs/runs/r1/final_result.json": "{}\n",
                           ".claude/skills/harbor-task-validator/SKILL.md": "old copy\n"})
    result = br.refresh(root, files, upstream, {SYNC})
    assert result.status == "updated" and result.patches == []
    assert (root / "RSI-Harness/src/engine.py").read_text() == NEW_ENGINE
    assert (root / "RSI-Harness/src/new.py").read_text() == "NEW = 1\n"
    assert (root / "RSI-Harness/logs/runs/r1/final_result.json").read_text() == "{}\n"
    for name in SKILL_NAMES:
        assert (root / f".agents/skills/{name}/SKILL.md").read_text() == f"# {name} v2\n"
    for name in br.LEGACY_CLUSTER_BUNDLED_SKILLS:
        assert not (root / f".agents/skills/{name}").exists()
    link = root / ".claude/skills"
    assert link.is_symlink() and os.readlink(link) == "../.agents/skills"
    assert (root / "README.md").read_text() == "# task\n"
    assert (root / ".rsi/provenance.json").read_text() == "{}\n"
    staged = run(root, "diff", "--cached", "--name-only").split()
    assert not any(path.startswith(("task/", ".rsi/", "README.md", "RSI-Harness/logs/runs/r1")) for path in staged)


def test_a_second_refresh_is_up_to_date(sources):
    tmp_path, files, upstream = sources
    root = task(tmp_path)
    br.refresh(root, files, upstream, {SYNC})
    run(root, "commit", "-q", "-m", "refresh")
    assert br.refresh(root, files, upstream, {SYNC}).status == "up_to_date"


def test_a_local_patch_is_merged_onto_the_new_version(sources):
    tmp_path, files, upstream = sources
    root = task(tmp_path)
    commit(root, {"RSI-Harness/src/engine.py": OLD_ENGINE.replace("x2 = 2\n", "x2 = 20\n")},
           "local fix", email="dev@example.com", name="Dev")
    result = br.refresh(root, files, upstream, {SYNC})
    assert result.status == "updated"
    (patch,) = result.patches
    assert (patch.status, patch.path, patch.names) == ("merged", "RSI-Harness/src/engine.py", ["Dev"])
    text = (root / "RSI-Harness/src/engine.py").read_text()
    assert "x2 = 20\n" in text and "x18 = 180\n" in text


def test_an_overlapping_patch_keeps_the_new_version_and_is_a_conflict(sources):
    tmp_path, files, upstream = sources
    root = task(tmp_path)
    commit(root, {"RSI-Harness/src/cli.py": "def main():\n    return 3\n"}, "local", email="dev@example.com")
    result = br.refresh(root, files, upstream, {SYNC})
    assert result.status == "conflict"
    assert [p.status for p in result.patches] == ["conflict"]
    assert (root / "RSI-Harness/src/cli.py").read_text() == NEW_CLI


def test_a_merge_that_does_not_compile_is_a_conflict(sources, monkeypatch):
    tmp_path, files, upstream = sources
    root = task(tmp_path)
    commit(root, {"RSI-Harness/src/cli.py": "def main(:\n    return 1\n"}, "local", email="dev@example.com")
    monkeypatch.setattr(br, "_merge", lambda ours, base, theirs: (b"def main(:\n    return 2\n", True))
    result = br.refresh(root, files, upstream, {SYNC})
    assert result.patches[0].reason == "the merged file does not compile"


def test_added_files_are_kept_and_caches_and_sync_edits_are_dropped(sources):
    tmp_path, files, upstream = sources
    root = task(tmp_path)
    commit(root, {"RSI-Harness/src/helper.py": "HELP = 1\n",
                  "RSI-Harness/src/__pycache__/x.pyc": "cache"}, "local", email="dev@example.com")
    commit(root, {"RSI-Harness/src/cli.py": "def main():\n    return 9\n"}, "sync fix")
    result = br.refresh(root, files, upstream, {SYNC})
    assert [(p.status, p.path) for p in result.patches] == [("kept_local_file", "RSI-Harness/src/helper.py")]
    assert result.replaced_sync_edits == ["RSI-Harness/src/cli.py"]
    assert (root / "RSI-Harness/src/helper.py").read_text() == "HELP = 1\n"
    assert not (root / "RSI-Harness/src/__pycache__").exists()
    assert (root / "RSI-Harness/src/cli.py").read_text() == NEW_CLI


def test_a_patch_in_a_legacy_skill_moves_to_the_cluster_name(sources):
    tmp_path, files, upstream = sources
    root = task(tmp_path)
    legacy = ".agents/skills/multi-node-rsi-task-runner/SKILL.md"
    commit(root, {legacy: "# multi-node-rsi-task-runner v1\nlocal note\n"}, "local", email="dev@example.com")
    result = br.refresh(root, files, upstream, {SYNC})
    (patch,) = result.patches
    assert patch.path == ".agents/skills/cluster-rsi-task-runner/SKILL.md"
    assert not (root / legacy).exists()


def test_pr_body_says_no_rerun_and_mentions_people():
    result = br.Result("task-d1", "conflict", mentions=["alice"], patches=[
        br.Patch("RSI-Harness/src/x.py", "merged", ["def"], ["Carol"], []),
        br.Patch("RSI-Harness/src/cli.py", "conflict", ["abc"], ["Bob"], ["bob"], "the change overlaps the new version"),
    ])
    body = br.pr_body(result, {"index": "1" * 40, "skills": "2" * 40})
    assert body.startswith("This automated update is not merged yet")
    assert "No extra validation or rerun is needed" in body
    assert "RSI-Skills" not in body and "2222222" not in body
    assert "cc @alice" in body
    conflict = "**not applied** (the change overlaps the new version); please port it. From abc by @bob."
    merged = "merged onto the new version. From def by Carol."
    assert body.index(conflict) < body.index(merged)


def test_pr_body_opening_says_whether_anything_is_needed():
    versions = {"index": "1" * 40, "skills": "2" * 40}
    clean = br.pr_body(br.Result("task-d1", "updated"), versions)
    kept = br.pr_body(br.Result("task-d1", "updated", patches=[br.Patch("a.py", "merged", ["d" * 40])]), versions)
    assert clean.startswith("This automated update has already been merged. Nothing is needed from you.")
    assert kept.startswith("This automated update has already been merged. Your local changes below were kept")
    assert "From ddddddd." in kept and "1111111`" in clean


def test_bundle_refuses_an_incomplete_index(tmp_path: Path):
    index = repo(tmp_path / "index")
    commit(index, {"RSI-Harness/README.md": "x\n"}, "partial")
    skill_repo = repo(tmp_path / "skills")
    commit(skill_repo, skills("v2", br.CLUSTER_BUNDLED_SKILLS), "skills")
    with pytest.raises(br.RefreshError, match="no complete RSI-Harness"):
        br.bundle(index, skill_repo)


def test_an_added_empty_file_is_kept_although_upstream_has_empty_files(sources):
    tmp_path, files, upstream = sources
    root = task(tmp_path)
    commit(root, {"RSI-Harness/src/ext/__init__.py": "", "RSI-Harness/src/ext/mod.py": "M = 1\n"},
           "local package", email="dev@example.com")
    result = br.refresh(root, files, upstream, {SYNC})
    kept = sorted(p.path for p in result.patches if p.status == "kept_local_file")
    assert kept == ["RSI-Harness/src/ext/__init__.py", "RSI-Harness/src/ext/mod.py"]
    assert (root / "RSI-Harness/src/ext/__init__.py").exists()


def test_a_local_deletion_is_reported_before_the_file_comes_back(sources):
    tmp_path, files, upstream = sources
    root = task(tmp_path)
    run(root, "rm", "-q", "RSI-Harness/src/cli.py")
    run(root, "commit", "-q", "-m", "drop cli", email="dev@example.com", name="Dev")
    result = br.refresh(root, files, upstream, {SYNC})
    assert result.status == "conflict"
    (patch,) = result.patches
    assert (patch.path, patch.names) == ("RSI-Harness/src/cli.py", ["Dev"])
    assert "deleted in this repository" in patch.reason


def test_a_real_claude_skills_directory_with_its_own_content_is_reported(sources):
    tmp_path, files, upstream = sources
    root = task(tmp_path, {".claude/skills/rsi-task-runner/SKILL.md": "# rsi-task-runner v1\n"})
    commit(root, {".claude/skills/my-skill/SKILL.md": "# mine\n"}, "own skill", email="dev@example.com")
    result = br.refresh(root, files, upstream, {SYNC})
    assert [(p.path, p.status) for p in result.patches] == [(".claude/skills/my-skill/SKILL.md", "conflict")]
    assert os.readlink(root / ".claude/skills") == "../.agents/skills"


def test_the_next_refresh_merges_from_what_the_last_refresh_installed(sources):
    tmp_path, files, upstream = sources
    index, skill_repo = tmp_path / "index", tmp_path / "skills"
    root = task(tmp_path)
    commit(root, {"RSI-Harness/src/engine.py": OLD_ENGINE.replace("x2 = 2\n", "x2 = 20\n")},
           "local fix", email="dev@example.com")
    assert br.refresh(root, files, upstream, {SYNC}).patches[0].status == "merged"
    installed = {"index": run(index, "rev-parse", "HEAD").strip(), "skills": run(skill_repo, "rev-parse", "HEAD").strip()}
    run(root, "commit", "-q", "-m", br.TITLE, "-m", br.REFRESH_SOURCES.format(**installed))
    newer = NEW_ENGINE.replace("x10 = 10\n", "x10 = 100\n")
    commit(index, {"RSI-Harness/src/engine.py": newer}, "newer Harness")
    result = br.refresh(root, br.bundle(index, skill_repo), br.Upstream(index, skill_repo, None), {SYNC})
    assert [p.status for p in result.patches] == ["merged"]
    assert (root / "RSI-Harness/src/engine.py").read_text() == newer.replace("x2 = 2\n", "x2 = 20\n")


def test_pr_body_lists_replaced_sync_edits():
    body = br.pr_body(br.Result("task-d1", "updated", replaced_sync_edits=["RSI-Harness/x.toml"]),
                      {"index": "1" * 40, "skills": "2" * 40})
    assert "### Earlier sync edits replaced" in body and "- `RSI-Harness/x.toml`" in body


class FakeGitHub:
    def __init__(self, open_prs=()):
        self.calls, self.open_prs = [], list(open_prs)

    def __call__(self, *args, data=None):
        self.calls.append(args)
        if args[:2] == ("pr", "list"):
            return json.dumps(self.open_prs)
        if args[:2] == ("pr", "create"):
            return "https://github.com/org/task-d1/pull/7\n"
        return ""


@pytest.fixture
def published(sources):
    tmp_path, files, upstream = sources
    tmp_path = tmp_path / "published"
    tmp_path.mkdir()
    origin = tmp_path / "origin.git"
    root = task(tmp_path)
    run(tmp_path, "clone", "-q", "--bare", str(root), str(origin))
    work = tmp_path / "work"
    run(tmp_path, "clone", "-q", str(origin), str(work / "task-d1"))
    clone = work / "task-d1"
    run(clone, "config", "user.email", "bot@example.invalid")
    run(clone, "config", "user.name", "bot")
    result = br.refresh(clone, files, upstream, {SYNC})
    return tmp_path, clone, origin, {"index": "1" * 40, "skills": "2" * 40}, result


def test_publish_pushes_opens_and_merges_with_the_recorded_sources(published, monkeypatch):
    _, clone, origin, versions, result = published
    fake = FakeGitHub()
    monkeypatch.setattr(br, "gh", fake)
    br.publish("org", clone, result, versions, merge=True)
    branch = f"{br.BRANCH_PREFIX}1111111-2222222"
    assert run(origin, "rev-parse", branch).strip() == run(clone, "rev-parse", "HEAD").strip()
    assert result.merged and result.pull_request.endswith("/pull/7")
    (merge,) = [c for c in fake.calls if c[:3] == ("api", "-X", "PUT")]
    assert f"commit_message={br.REFRESH_SOURCES.format(**versions)}" in merge


def test_publish_retries_a_merge_github_is_not_ready_for(published, monkeypatch):
    _, clone, _, versions, result = published
    fake, attempts = FakeGitHub(), []

    def flaky(*args, data=None):
        if args[:3] == ("api", "-X", "PUT") and len(attempts) < 2:
            attempts.append(args)
            raise br.RefreshError("gh api -X failed: gh: Base branch was modified. (HTTP 405)")
        return fake(*args, data=data)

    monkeypatch.setattr(br, "gh", flaky)
    monkeypatch.setattr(br.time, "sleep", lambda seconds: None)
    br.publish("org", clone, result, versions, merge=True)
    assert len(attempts) == 2 and result.merged


def test_publish_leaves_a_branch_with_a_contributors_commits_alone(published, monkeypatch):
    tmp_path, clone, origin, versions, result = published
    branch = f"{br.BRANCH_PREFIX}1111111-2222222"
    other = tmp_path / "other"
    run(tmp_path, "clone", "-q", str(origin), str(other))
    commit(other, {"port.txt": "ported\n"}, "port", email="dev@example.com")
    run(other, "push", "-q", "origin", f"HEAD:refs/heads/{branch}")
    before = run(origin, "rev-parse", branch).strip()
    monkeypatch.setattr(br, "gh", FakeGitHub())
    br.publish("org", clone, result, versions, merge=True)
    assert run(origin, "rev-parse", branch).strip() == before
    assert not result.merged and "commits by others" in result.detail


def test_listed_discussions_and_prefixes_are_skipped(monkeypatch):
    listed = [{"name": n, "isArchived": False} for n in
              ("a-d1", "b-d154", "c-tts-d154", "d-d257", "x-e-d9", "notes")]
    monkeypatch.setattr(br, "gh", lambda *args, data=None: json.dumps(listed))
    assert br.task_repositories("org", [], ["x-"], {"154", "257"}) == ["a-d1"]
