"""Trusted local completed-work checkpoints, outside ephemeral runner storage."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import shutil
import stat
import subprocess
import tarfile
import tempfile
import time
from pathlib import Path

REPOSITORY = "OpenRSI-Foundation/RSI-Skills"
_SHA = re.compile(r"[0-9a-f]{40}\Z")
_NUMBER = re.compile(r"[1-9][0-9]*\Z")
OUTPUT_FIELDS = {
    "prepare": {"mode", "changed", "state_changed", "preparation_sha256"},
    "assumptions": {"status", "phase", "auto_bound", "changed", "reply_artifact_sha256", "reply_kind"},
    "apply": {"result", "changed", "validation_attestation_sha256", "task_tree_sha256"},
    "selection": {"slug"},
    "blocked-artifact": {"reply_artifact_sha256", "kind"},
    "publication-binding": {"binding_sha256"},
}


class CheckpointError(RuntimeError):
    pass


def _json(path: Path):
    return json.loads(path.read_bytes())


def _write_json(path: Path, value: object) -> None:
    path.write_text(json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n")
    path.chmod(0o600)


def _directory(path: Path, *, trusted: bool = False) -> None:
    metadata = path.lstat()
    if not stat.S_ISDIR(metadata.st_mode) or path.is_symlink():
        raise CheckpointError("checkpoint directory was invalid")
    if trusted and (metadata.st_uid != os.geteuid() or metadata.st_mode & 0o077):
        raise CheckpointError("checkpoint directory was not controller-owned")


def _entries(root: Path, *, trusted: bool = False, exclude: frozenset[str] = frozenset()):
    _directory(root, trusted=trusted)
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root)
        if relative.parts[0] in exclude:
            continue
        metadata = path.lstat()
        if path.is_symlink() or not (stat.S_ISDIR(metadata.st_mode) or stat.S_ISREG(metadata.st_mode)):
            raise CheckpointError("checkpoint contains an unsafe file")
        if trusted and (metadata.st_uid != os.geteuid() or metadata.st_mode & 0o077):
            raise CheckpointError("checkpoint file was not controller-owned")
        yield path, relative, metadata


def _snapshot(root: Path, *, trusted: bool = False, exclude: frozenset[str] = frozenset()):
    return {
        str(relative): {"sha256": hashlib.sha256(path.read_bytes()).hexdigest(), "executable": bool(metadata.st_mode & 0o111)}
        for path, relative, metadata in _entries(root, trusted=trusted, exclude=exclude)
        if stat.S_ISREG(metadata.st_mode)
    }


def _copy(source: Path, destination: Path, *, exclude: frozenset[str] = frozenset()) -> None:
    entries = list(_entries(source, exclude=exclude))
    destination.mkdir(parents=True, mode=0o700)
    destination.chmod(0o700)
    for path, relative, metadata in entries:
        target = destination / relative
        if stat.S_ISDIR(metadata.st_mode):
            target.mkdir(mode=0o700)
        else:
            shutil.copyfile(path, target, follow_symlinks=False)
            target.chmod(0o700 if metadata.st_mode & 0o111 else 0o600)


def _remote_snapshot(root: Path):
    if not (root / ".git").exists():
        return _snapshot(root)
    environment = dict(os.environ)
    environment.update({"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "safe.directory", "GIT_CONFIG_VALUE_0": str(root.resolve())})
    result = subprocess.run(["git", "archive", "HEAD"], cwd=root, env=environment, capture_output=True, check=False, timeout=30)
    if result.returncode:
        raise CheckpointError("current State tree could not be inspected")
    snapshot = {}
    with tarfile.open(fileobj=io.BytesIO(result.stdout)) as archive:
        for entry in archive:
            if entry.isdir():
                continue
            if not entry.isfile() or entry.name.startswith("/") or ".." in Path(entry.name).parts:
                raise CheckpointError("current State tree was unsafe")
            stream = archive.extractfile(entry)
            if stream is None:
                raise CheckpointError("current State tree could not be inspected")
            snapshot[entry.name] = {"sha256": hashlib.sha256(stream.read()).hexdigest(), "executable": bool(entry.mode & 0o111)}
    return snapshot


def _outputs(value: object) -> dict[str, dict[str, str]]:
    if not isinstance(value, dict) or set(value) - set(OUTPUT_FIELDS):
        raise CheckpointError("checkpoint step outputs were invalid")
    result = {}
    for step, fields in value.items():
        if not isinstance(fields, dict) or set(fields) - OUTPUT_FIELDS[step]:
            raise CheckpointError("checkpoint step outputs were invalid")
        if any(not isinstance(item, str) or len(item) > 256 or "\n" in item or "\r" in item for item in fields.values()):
            raise CheckpointError("checkpoint step outputs were invalid")
        result[step] = dict(fields)
    return result


def _science(value: dict) -> dict:
    candidate = value["candidate_state"]
    actors = {(actor["login"], actor["id"]) for actor in value["authorized_actors"]}
    trigger = value["dispatch"]["triggering_comment_node_id"]
    commands = [
        comment for comment in value["comments"]["comments"]
        if comment["node_id"] == trigger or (
            (comment["author_login"], comment["author_id"]) in actors
            and (comment["body"].strip().startswith("/task") or comment["body"].strip() == "/reset")
        )
    ]
    return {
        "dispatch": value["dispatch"],
        "identity": {key: candidate[key] for key in ("source", "proposal", "skills", "public")},
        "proposal": value["public_input_sha256"]["proposal"],
        "commands": sorted(commands, key=lambda item: item["node_id"]),
    }


def _namespace(root: Path, run_id: str, *, create: bool = False) -> Path:
    if not _NUMBER.fullmatch(run_id):
        raise CheckpointError("checkpoint run ID was invalid")
    _directory(root)
    namespace = root / "trusted"
    run = namespace / run_id
    for path in (namespace, run):
        if create:
            path.mkdir(mode=0o700, exist_ok=True)
        if path.exists():
            _directory(path, trusted=True)
    return run


def save_checkpoint(
    root: Path, *, run_id: str, attempt: str, skills_commit: str,
    expected_head: str, preparation: Path, proposed_state: Path, controller: Path,
    outputs: dict, now: float | None = None,
) -> Path:
    if not _NUMBER.fullmatch(attempt) or not _SHA.fullmatch(skills_commit) or not _SHA.fullmatch(expected_head):
        raise CheckpointError("checkpoint identity was invalid")
    value = _json(preparation)
    _science(value)
    outputs = _outputs(outputs)
    # Only these controller-owned roots enter the archive. The Codex homes,
    # runner environment and checkout .git directories are never inputs. Do not
    # filter scientific task fixtures by filename or content.
    if any((controller / name).exists() for name in ("auth.json", ".codex")):
        raise CheckpointError("controller credential material cannot enter a checkpoint")
    run = _namespace(root, run_id, create=True)
    destination = run / attempt
    if destination.exists():
        raise CheckpointError("checkpoint already exists for this attempt")
    partial = Path(tempfile.mkdtemp(prefix=".partial-", dir=run))
    try:
        _copy(proposed_state, partial / "proposed-state")
        _copy(controller, partial / "controller", exclude=frozenset({"proposed-state", "recovery-outputs.json"}))
        shutil.copyfile(preparation, partial / "preparation.json")
        (partial / "preparation.json").chmod(0o600)
        _write_json(partial / "outputs.json", outputs)
        manifest = {
            "schema": 1, "repository": REPOSITORY, "run_id": run_id, "attempt": attempt,
            "skills_commit": skills_commit, "expected_head": expected_head,
            "created_at": time.time() if now is None else now,
            "files": _snapshot(partial, trusted=True),
        }
        _write_json(partial / "manifest.json", manifest)
        for path, _, metadata in _entries(partial, trusted=True):
            if stat.S_ISREG(metadata.st_mode):
                with path.open("rb") as stream:
                    os.fsync(stream.fileno())
        os.rename(partial, destination)
        descriptor = os.open(run, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    except Exception:
        shutil.rmtree(partial, ignore_errors=True)
        raise
    return destination


def restore_checkpoint(
    root: Path, *, run_id: str, skills_commit: str, expected_head: str,
    preparation: Path, state_root: Path, controller: Path, workspace_run: Path,
    now: float | None = None,
) -> dict:
    del now  # Episode deadlines belong to the durable recovery controller.
    absent = {"restored": False, "already_applied": False, "outputs": {}}
    if not root.exists():
        return absent
    run = _namespace(root, run_id)
    if not run.exists():
        return absent
    attempts = sorted((path for path in run.iterdir() if _NUMBER.fullmatch(path.name)), key=lambda path: int(path.name), reverse=True)
    if not attempts:
        return absent
    saved = attempts[0]
    _directory(saved, trusted=True)
    actual = _snapshot(saved, trusted=True)
    manifest = _json(saved / "manifest.json")
    actual.pop("manifest.json", None)
    if manifest.get("schema") != 1 or manifest.get("files") != actual:
        raise CheckpointError("checkpoint integrity could not be verified")
    if manifest.get("repository") != REPOSITORY or manifest.get("run_id") != run_id or manifest.get("skills_commit") != skills_commit:
        return absent
    original = _json(saved / "preparation.json")
    current = _json(preparation)
    if _science(original) != _science(current):
        return absent
    already_applied = _remote_snapshot(state_root) == _snapshot(saved / "proposed-state", trusted=True)
    if not already_applied and (
        manifest["expected_head"] != expected_head
        or any(original.get(key) != current.get(key) for key in ("state_before", "candidate_state", "plan", "confirm_comment_id"))
    ):
        return absent
    outputs = _outputs(_json(saved / "outputs.json"))
    if controller.exists():
        _directory(controller)
        # Preserve the newly observed dispatch; overwrite only verified saved files.
        for path, relative, metadata in _entries(saved / "controller", trusted=True):
            target = controller / relative
            if target.is_symlink():
                raise CheckpointError("restore target was unsafe")
            if stat.S_ISDIR(metadata.st_mode):
                target.mkdir(parents=True, exist_ok=True, mode=0o700)
            else:
                target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                shutil.copyfile(path, target)
                target.chmod(0o700 if metadata.st_mode & 0o111 else 0o600)
    else:
        _copy(saved / "controller", controller)
    _copy(saved / "proposed-state", controller / "proposed-state")
    workspace_run.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(saved / "preparation.json", workspace_run / "preparation.json")
    (workspace_run / "preparation.json").chmod(0o600)
    _write_json(controller / "recovery-outputs.json", outputs)
    # State/reply consumers require the saved completed state even if the remote
    # still contains the pre-generation state. The later push rechecks Git HEAD.
    for path, relative, metadata in _entries(saved / "proposed-state", trusted=True):
        target = state_root / relative
        if target.is_symlink():
            raise CheckpointError("State restore target was unsafe")
        if stat.S_ISDIR(metadata.st_mode):
            target.mkdir(parents=True, exist_ok=True, mode=0o700)
        else:
            target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            shutil.copyfile(path, target)
            target.chmod(0o700 if metadata.st_mode & 0o111 else 0o600)
    return {"restored": True, "already_applied": already_applied, "outputs": outputs}


def _current_outputs() -> dict:
    result = {}
    for step, fields in OUTPUT_FIELDS.items():
        raw = json.loads(os.environ.get("RSI_OUTPUT_" + step.upper().replace("-", "_"), "{}"))
        if not isinstance(raw, dict):
            raise CheckpointError("current step outputs were invalid")
        result[step] = {field: raw[field] for field in fields if field in raw}
    return _outputs(result)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=("save", "restore", "outputs"))
    args = parser.parse_args()
    try:
        if os.environ.get("GITHUB_REPOSITORY") != REPOSITORY:
            raise CheckpointError("checkpoint repository was invalid")
        controller = Path(os.environ["RSI_CONTROLLER_ROOT"])
        workspace = Path(os.environ["GITHUB_WORKSPACE"])
        if args.command == "outputs":
            output_file = controller / "recovery-outputs.json"
            outputs = _outputs(_json(output_file)) if os.environ.get("RSI_RESTORED") == "true" else _current_outputs()
            _write_json(output_file, outputs)
            with Path(os.environ["GITHUB_OUTPUT"]).open("a") as stream:
                for step, fields in OUTPUT_FIELDS.items():
                    for field in sorted(fields):
                        stream.write(f"{step.replace('-', '_')}_{field}={outputs.get(step, {}).get(field, '')}\n")
            return 0
        parameters = dict(
            root=Path(os.environ.get("RSI_RECOVERY_ROOT", "/rsi-recovery")),
            run_id=os.environ["GITHUB_RUN_ID"], skills_commit=os.environ["GITHUB_SHA"],
            expected_head=os.environ["RSI_EXPECTED_STATE_HEAD"],
            preparation=workspace / "agent-workspace/run/preparation.json", controller=controller,
        )
        if args.command == "save":
            save_checkpoint(**parameters, attempt=os.environ["GITHUB_RUN_ATTEMPT"],
                            proposed_state=controller / "proposed-state", outputs=_json(controller / "recovery-outputs.json"))
        else:
            result = restore_checkpoint(**parameters, state_root=workspace / "trusted/state", workspace_run=workspace / "agent-workspace/run")
            with Path(os.environ["GITHUB_OUTPUT"]).open("a") as stream:
                stream.write(f"restored={str(result['restored']).lower()}\nalready_applied={str(result['already_applied']).lower()}\n")
            if result["restored"]:
                uid, gid = int(os.environ["RSI_RUNNER_UID"]), int(os.environ["RSI_RUNNER_GID"])
                for root in (controller, workspace / "agent-workspace/run", workspace / "trusted/state"):
                    for path in (root, *root.rglob("*")):
                        if ".git" not in path.relative_to(root).parts:
                            os.chown(path, uid, gid, follow_symlinks=False)
        return 0
    except (CheckpointError, OSError, ValueError, KeyError, TypeError):
        print("recovery-checkpoint: trusted checkpoint operation failed", file=__import__("sys").stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
