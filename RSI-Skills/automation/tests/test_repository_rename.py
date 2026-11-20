from __future__ import annotations

import hashlib
import json
from dataclasses import replace

import pytest

from automation.discussion_task import cli, publish
from automation.discussion_task.models import TaskState
from automation.discussion_task.publication_state import RepositoryReservation
from automation.repository_identity import LEGACY_PUBLIC_REPOSITORIES
from automation.runner.github_recovery import RecoveryController, Store
from .test_github_recovery import controller
from .test_publication_state import _state
from .test_publish import make_repository


@pytest.mark.parametrize("repository", LEGACY_PUBLIC_REPOSITORIES)
def test_published_state_migrates_names_without_changing_task_identity(repository):
    current = _state(phase="PUBLISHED", reserved=True).to_dict()
    legacy = json.loads(json.dumps(current))
    legacy["source"]["repository"] = repository
    legacy["source"]["discussion_url"] = f"https://github.com/{repository}/discussions/128"
    legacy["public"]["repository"] = repository
    legacy["skills"]["repository"] = "RSI-Index/RSI-Skills"
    legacy["publication"]["repository_url"] = "https://github.com/RSI-Index/safe-task-d128"

    assert TaskState.from_dict(legacy).to_dict() == current
    assert legacy["source"]["repository"] == repository


def test_legacy_reservation_retains_original_digest_validation(tmp_path):
    raw = {
        "schema": 1,
        "repository_name": "safe-task-d128",
        "repository_id": "9001",
        "repository_url": "https://github.com/RSI-Index/safe-task-d128",
        "task_tree_sha256": "a" * 64,
        "publication_key": "b" * 64,
    }
    body = cli._json_bytes(raw)
    path = tmp_path / "reservation.json"
    path.write_bytes(body)

    reservation = cli._read_reservation(str(path), hashlib.sha256(body).hexdigest())
    assert reservation.repository_url == "https://github.com/OpenRSI-Foundation/safe-task-d128"
    assert path.read_bytes() == body
    with pytest.raises(cli.InvalidInput, match="digest"):
        cli._read_reservation(str(path), "c" * 64)
    with pytest.raises(ValueError):
        RepositoryReservation.from_dict(raw | {"repository_url": "https://github.com/unrelated/safe-task-d128"})


@pytest.mark.parametrize("repository", LEGACY_PUBLIC_REPOSITORIES)
def test_legacy_provenance_keeps_original_verified_bytes(tmp_path, repository):
    root, state, provenance, manifest = make_repository(tmp_path)
    provenance["source"]["discussion_url"] = f"https://github.com/{repository}/discussions/128"
    body = json.dumps(provenance, sort_keys=True, indent=2).encode() + b"\n"
    (root / ".rsi/provenance.json").write_bytes(body)
    manifest = replace(manifest, provenance_bytes=body)

    cli._validate_local_manifest(manifest, state)
    _, verified = publish._validate_assembled(root, "safe-task", state, manifest)
    assert verified == body
    assert (root / ".rsi/provenance.json").read_bytes() == body


def test_recovery_restart_migrates_ledger_without_repeating_rerun(tmp_path):
    control, store, github = controller(tmp_path)
    control.tick(now=200)
    control.tick(now=800)
    assert len(github.reruns) == 1
    episode = store.episodes()[0]
    data = store.load()
    for section in ("tracked", "episodes", "handled"):
        legacy = {}
        for key, value in data[section].items():
            if isinstance(value, dict):
                value = dict(value, repository="RSI-Index/RSI-Skills")
            legacy[key.replace("OpenRSI-Foundation/", "RSI-Index/", 1)] = value
        data[section] = legacy
    data["handled"]["RSI-Index/RSIs-First-Exam/99"] = 2
    store.save(data)

    restarted = Store(store.root, enabled_at=900)
    assert restarted.episodes()[0] == episode
    assert restarted.load()["handled"] == {"OpenRSI-Foundation/OpenRSI-Index/99": 2}
    RecoveryController(restarted, github).tick(now=801)
    assert len(github.reruns) == 1
    assert restarted.episodes()[0].id == episode.id
