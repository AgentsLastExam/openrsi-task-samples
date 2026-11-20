from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path


def _state(public_commit: str) -> dict[str, object]:
    return {
        "schema": 1,
        "source": {
            "repository": "OpenRSI-Foundation/OpenRSI-Index",
            "discussion_number": 128,
            "discussion_node_id": "D_kw128",
            "discussion_url": "https://github.com/OpenRSI-Foundation/OpenRSI-Index/discussions/128",
            "author_login": "author",
            "author_id": 42,
        },
        "proposal": {
            "sha256": "b" * 64,
            "decision": "Accept",
            "review_comment_id": "DC_review",
        },
        "skills": {"repository": "OpenRSI-Foundation/RSI-Skills", "commit": "a" * 40},
        "public": {
            "repository": "OpenRSI-Foundation/OpenRSI-Index",
            "commit": public_commit,
        },
        "phase": "ASSUMPTIONS",
        "result": None,
        "commands": {"processed_comment_ids": []},
        "confirmation": {
            "version": 0,
            "sha256": None,
            "confirmed_by_comment_id": None,
        },
        "publication": {
            "repository_name": None,
            "repository_id": None,
            "repository_url": None,
            "task_tree_sha256": None,
        },
    }


def _select(
    state_path: Path,
    *,
    branch_existed: bool,
    remote_main_commit: str = "",
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "automation.discussion_task.public_revision",
            "--state",
            str(state_path),
            "--branch-existed",
            str(branch_existed).lower(),
            "--remote-main-commit",
            remote_main_commit,
        ],
        check=False,
        capture_output=True,
        text=True,
    )


def test_new_discussion_selects_current_public_main_commit(tmp_path: Path) -> None:
    latest = "c" * 40

    result = _select(
        tmp_path / "missing-state.json",
        branch_existed=False,
        remote_main_commit=latest,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout == latest + "\n"


def test_existing_discussion_keeps_state_commit_when_public_main_advances(
    tmp_path: Path,
) -> None:
    pinned = "c" * 40
    state_path = tmp_path / "state.json"
    state_path.write_text(json.dumps(_state(pinned)), encoding="utf-8")

    result = _select(
        state_path,
        branch_existed=True,
        remote_main_commit="d" * 40,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout == pinned + "\n"


def test_schema_two_pass_proposal_decision_keeps_state_schema_one_compatible(
    tmp_path: Path,
) -> None:
    pinned = "c" * 40
    state_path = tmp_path / "state.json"
    value = _state(pinned)
    value["proposal"] = dict(value["proposal"], decision="Pass")
    state_path.write_text(json.dumps(value), encoding="utf-8")

    result = _select(state_path, branch_existed=True, remote_main_commit="d" * 40)

    assert result.returncode == 0, result.stderr
    assert result.stdout == pinned + "\n"


def test_new_discussion_rejects_a_mutable_or_malformed_remote_revision(
    tmp_path: Path,
) -> None:
    result = _select(
        tmp_path / "missing-state.json",
        branch_existed=False,
        remote_main_commit="main",
    )

    assert result.returncode != 0
    assert "exact lowercase commit" in result.stderr


def test_existing_discussion_requires_a_valid_state_file(tmp_path: Path) -> None:
    result = _select(tmp_path / "missing-state.json", branch_existed=True)

    assert result.returncode != 0
    assert "existing State" in result.stderr
