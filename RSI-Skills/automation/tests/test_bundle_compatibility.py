from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from automation.discussion_task.cli import (
    InvalidInput,
    _manifest,
    _manifest_dict,
    _validate_local_manifest,
)
from automation.discussion_task.generated_tree import CLUSTER_BUNDLED_SKILLS
from automation.discussion_task.publish import (
    Publisher,
    PublisherError,
    _validate_assembled,
    _validate_provenance,
)

from .test_generated_tree import make_legacy_manifest
from .test_publish import (
    FakeHTTP,
    FakeRunner,
    TOKEN,
    make_repository,
    provenance_payload,
    repo_payload,
    response,
    state,
)


def legacy_repository(tmp_path: Path):
    repository, current, provenance, manifest = make_repository(tmp_path)
    manifest = make_legacy_manifest(repository, current, manifest)
    return repository, current, json.loads(manifest.provenance_bytes), manifest


@pytest.mark.parametrize("schema", [1, 2, 3])
def test_manifest_round_trip_and_exact_local_validation(tmp_path: Path, schema: int):
    repository, current, provenance, manifest = make_repository(tmp_path)
    if schema != 3:
        manifest = make_legacy_manifest(repository, current, manifest, schema=schema)
        provenance = json.loads(manifest.provenance_bytes)
    path = tmp_path / "manifest.json"
    serialized = _manifest_dict(manifest)
    path.write_text(json.dumps(serialized))
    restored = _manifest(str(path))
    assert restored == manifest
    assert serialized["schema"] == schema
    assert ("cluster_runner_tree_sha256" in serialized) == (schema != 1)
    _validate_local_manifest(restored, current, validation_attestation_sha256="d" * 64)
    assert (
        _validate_assembled(repository, "safe-task", current, restored)[0] == provenance
    )
    assert (repository / "README.md").read_bytes() == manifest.readme_bytes
    assert (
        repository / ".rsi/provenance.json"
    ).read_bytes() == manifest.provenance_bytes


@pytest.mark.parametrize(
    "mutation",
    ["bool-schema", "future-schema", "downgrade", "missing", "invalid", "extra"],
)
def test_manifest_reader_rejects_ambiguous_bundle_contract(
    tmp_path: Path, mutation: str
):
    *_, manifest = make_repository(tmp_path)
    value = _manifest_dict(manifest)
    if mutation == "bool-schema":
        value["schema"] = True
    elif mutation == "future-schema":
        value["schema"] = 4
    elif mutation == "downgrade":
        value["schema"] = 1
    elif mutation == "missing":
        value.pop("cluster_validator_tree_sha256")
    elif mutation == "invalid":
        value["cluster_runner_tree_sha256"] = None
    else:
        value["generator_tree_sha256"] = "a" * 64
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(value))
    with pytest.raises(InvalidInput):
        _manifest(str(path))


@pytest.mark.parametrize("schema", [1, 2, 3])
def test_published_bundle_retry_does_not_push_or_rewrite(tmp_path: Path, schema: int):
    repository, current, provenance, manifest = make_repository(tmp_path)
    if schema != 3:
        manifest = make_legacy_manifest(repository, current, manifest, schema=schema)
        provenance = json.loads(manifest.provenance_bytes)
    current = state(repository_id="9001", task_hash=manifest.task_tree_sha256)
    http = FakeHTTP(
        [
            response(repo_payload(size=12)),
            response(provenance_payload(provenance)),
            response({}, 204),
            response({}, 204),
        ]
    )
    runner = FakeRunner()
    result = Publisher(
        TOKEN,
        http=http,
        runner=runner,
        reserve_repository=lambda *_: pytest.fail("already reserved"),
        api_url="https://api.github.test",
    ).publish(repository, "safe-task", current, manifest=manifest)
    assert result.pushed is False
    assert result.created is False
    assert not runner.calls
    assert (
        repository / ".rsi/provenance.json"
    ).read_bytes() == manifest.provenance_bytes


def test_new_bundle_does_not_silently_upgrade_published_legacy_repo(tmp_path: Path):
    repository, _, provenance, manifest = make_repository(tmp_path)
    legacy = dict(provenance, schema=1)
    legacy.pop("bundle_hashes")
    http = FakeHTTP(
        [response(repo_payload(size=12)), response(provenance_payload(legacy))]
    )
    runner = FakeRunner()
    with pytest.raises(PublisherError, match="not owned by this task publication"):
        Publisher(
            TOKEN,
            http=http,
            runner=runner,
            reserve_repository=lambda *_: pytest.fail("must not reserve"),
            api_url="https://api.github.test",
        ).publish(
            repository,
            "safe-task",
            state(repository_id="9001", task_hash=manifest.task_tree_sha256),
            manifest=manifest,
        )
    assert not runner.calls
    assert all(request["method"] == "GET" for request in http.requests)


def test_legacy_manifest_cannot_authorize_an_extra_skill(tmp_path: Path):
    repository, current, _, manifest = legacy_repository(tmp_path)
    added = repository / ".agents/skills" / CLUSTER_BUNDLED_SKILLS[0]
    added.mkdir()
    (added / "SKILL.md").write_text("unexpected support content\n")
    with pytest.raises(InvalidInput):
        _validate_local_manifest(manifest, current)
    with pytest.raises(PublisherError):
        _validate_assembled(repository, "safe-task", current, manifest)
    with pytest.raises(InvalidInput):
        _validate_local_manifest(manifest, current)


@pytest.mark.parametrize(
    "mutation", ["missing", "extra", "invalid", "downgrade", "rename-schema", "different"]
)
def test_provenance_binds_exact_new_bundle_hashes(tmp_path: Path, mutation: str):
    repository, current, provenance, manifest = make_repository(tmp_path)
    if mutation == "missing":
        provenance["bundle_hashes"].pop(CLUSTER_BUNDLED_SKILLS[0])
    elif mutation == "extra":
        provenance["bundle_hashes"]["harbor-task-agent"] = "a" * 64
    elif mutation == "invalid":
        provenance["bundle_hashes"][CLUSTER_BUNDLED_SKILLS[0]] = None
    elif mutation == "downgrade":
        provenance["schema"] = 1
    elif mutation == "rename-schema":
        provenance["schema"] = 2
    else:
        provenance["bundle_hashes"][CLUSTER_BUNDLED_SKILLS[0]] = "f" * 64
    if mutation != "different":
        with pytest.raises(PublisherError):
            _validate_provenance(provenance)
    body = (json.dumps(provenance, sort_keys=True, indent=2) + "\n").encode()
    (repository / ".rsi/provenance.json").write_bytes(body)
    manifest = replace(manifest, provenance_bytes=body)
    with pytest.raises(PublisherError):
        _validate_assembled(repository, "safe-task", current, manifest)
    with pytest.raises(InvalidInput):
        _validate_local_manifest(manifest, current)
