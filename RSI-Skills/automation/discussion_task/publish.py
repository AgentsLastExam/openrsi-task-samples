from __future__ import annotations

from .source import SOURCE

import base64
import binascii
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from automation.repository_identity import canonical_discussion_url

from automation.github_retry import (
    GitHubTransientError, REQUEST_TIMEOUT_SECONDS, retry_call,
    transient_http_error, transport_error,
)

from .generated_tree import (
    AssemblyManifest,
    BUNDLED_SKILLS,
    LOCAL_BUNDLED_SKILLS,
    LEGACY_CLUSTER_BUNDLED_SKILLS,
    GeneratedTreeError,
    manifest_skill_hashes,
    repository_name,
    task_tree_hash,
)
from .github_api import API_VERSION, HTTPResponse
from .git_retry import run_git_with_retry
from .models import FinalStatus, Phase, TaskState
from .publication_state import (
    RepositoryReservation,
    publication_key,
)
from .state_git import CommandResult

_ORGANIZATION = "OpenRSI-Foundation"
_TEAM = "all-crowdsourcing-write"
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_COMMIT = re.compile(r"[0-9a-f]{40}\Z")
_NODE_ID = re.compile(r"[A-Za-z0-9_-]{1,200}\Z")
_LOGIN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})\Z")
_REPOSITORY_ID = re.compile(r"[1-9][0-9]*\Z")
_PROVENANCE_KEYS = frozenset(
    {
        "schema",
        "source",
        "proposal_sha256",
        "confirmation_sha256",
        "skills_commit",
        "public_commit",
        "task_tree_sha256",
        "final_status",
        "static_validation",
        "compiler_validation",
        "validation_attestation_sha256",
        "initial_review_decision",
        "rereview_decision",
        "correction_count",
    }
)
_SOURCE_KEYS = frozenset(
    {"discussion_url", "discussion_node_id", "discussion_number"}
)
_SUCCESSFUL = frozenset(
    {
        FinalStatus.PASS.value,
        FinalStatus.REVIEWED_WITH_FINAL_CORRECTIONS.value,
    }
)
_REVIEW_DECISIONS = frozenset({"PASS", "CHANGES_REQUIRED", "BLOCKED"})
_MAX_PROVENANCE_BYTES = 64 * 1024
# A first publication transfers the bundled Harness as well as the task. Give
# that transfer its own bound instead of the short REST request timeout.
_PUSH_TIMEOUT_SECONDS = 300


class PublisherError(RuntimeError):
    """A fixed publication failure which contains no token or private content."""


class PublicationOperationError(PublisherError):
    """Allowlisted diagnostics; never retain a URL, token, or response body."""

    def __init__(self, message: str, *, operation: str, status: int | None = None,
                 returncode: int | None = None) -> None:
        self.operation = operation if operation in {
            "publication.rest.get", "publication.rest.post", "publication.rest.put",
            "publication.git.init", "publication.git.add", "publication.git.commit",
            "publication.git.push", "publication.git.rev-parse", "publication.git.ls-remote",
        } else "publication"
        self.status = status if type(status) is int and 100 <= status <= 599 else None
        self.returncode = returncode if type(returncode) is int and -255 <= returncode <= 255 else None
        super().__init__(message)


class HTTPTransport(Protocol):
    def request(
        self,
        *,
        method: str,
        url: str,
        headers: dict[str, str],
        body: bytes | None,
    ) -> HTTPResponse: ...


class PublishRunner(Protocol):
    def __call__(
        self,
        argv: Sequence[str],
        *,
        cwd: Path,
        env: Mapping[str, str] | None = None,
    ) -> CommandResult: ...


ReserveRepository = Callable[[str, str, str, str], None]


@dataclass(frozen=True)
class PublishedRepository:
    name: str
    repository_id: str
    url: str
    created: bool
    pushed: bool
    team_access: bool = True


@dataclass(frozen=True)
class _Repository:
    name: str
    repository_id: str
    url: str
    clone_url: str
    size: int
    description: str | None


class _UrllibTransport:
    def request(
        self,
        *,
        method: str,
        url: str,
        headers: dict[str, str],
        body: bytes | None,
    ) -> HTTPResponse:
        request = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
                return HTTPResponse(response.status, response.read(), dict(response.headers))
        except urllib.error.HTTPError as error:
            return HTTPResponse(error.code, error.read(), dict(error.headers))


def _subprocess_runner(
    argv: Sequence[str],
    *,
    cwd: Path,
    env: Mapping[str, str] | None = None,
) -> CommandResult:
    try:
        completed = subprocess.run(
            list(argv),
            cwd=cwd,
            env=None if env is None else dict(env),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
            timeout=(
                _PUSH_TIMEOUT_SECONDS if len(argv) > 1 and argv[1] == "push"
                else REQUEST_TIMEOUT_SECONDS if len(argv) > 1 and argv[1] in {"fetch", "ls-remote"}
                else None
            ),
        )
    except OSError:
        raise PublisherError("publication Git command could not be started") from None
    return CommandResult(completed.returncode, completed.stdout, completed.stderr)


def _exact(value: object, keys: frozenset[str]) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != keys:
        raise PublisherError("local provenance was invalid")
    return value


def _string(value: object) -> str:
    if not isinstance(value, str) or not value:
        raise PublisherError("local provenance was invalid")
    return value


def _decode_github_base64(value: str) -> bytes:
    try:
        return base64.b64decode(value, validate=True)
    except binascii.Error:
        pass
    # GitHub's Contents API wraps Base64 at 60 characters and appends LF.
    # Normalize only that exact wire format, then retain strict validation.
    if "\r" in value or not value.endswith("\n"):
        raise ValueError
    lines = value[:-1].split("\n")
    if (
        not lines
        or any(len(line) != 60 for line in lines[:-1])
        or not 1 <= len(lines[-1]) <= 60
    ):
        raise ValueError
    return base64.b64decode("".join(lines), validate=True)


def _validate_provenance(value: object) -> dict[str, Any]:
    if type(value) is not dict or type(value.get("schema")) is not int:
        raise PublisherError("local provenance was invalid")
    schema = value["schema"]
    if schema not in {1, 2, 3}:
        raise PublisherError("local provenance was invalid")
    item = _exact(
        value, _PROVENANCE_KEYS | ({"bundle_hashes"} if schema in {2, 3} else set())
    )
    if schema in {2, 3}:
        names = (
            LOCAL_BUNDLED_SKILLS + LEGACY_CLUSTER_BUNDLED_SKILLS
            if schema == 2 else BUNDLED_SKILLS
        )
        bundle_hashes = _exact(
            item["bundle_hashes"], frozenset((*names, "RSI-Harness"))
        )
        if any(
            _SHA256.fullmatch(_string(digest)) is None
            for digest in bundle_hashes.values()
        ):
            raise PublisherError("local provenance was invalid")
    source = _exact(item["source"], _SOURCE_KEYS)
    number = source["discussion_number"]
    if type(number) is not int or number < 1:
        raise PublisherError("local provenance was invalid")
    node_id = _string(source["discussion_node_id"])
    url = _string(source["discussion_url"])
    if (
        _NODE_ID.fullmatch(node_id) is None
        or canonical_discussion_url(url, number)
        != f"https://github.com/{SOURCE.repository}/discussions/{number}"
    ):
        raise PublisherError("local provenance was invalid")
    for key in (
        "proposal_sha256",
        "confirmation_sha256",
        "task_tree_sha256",
        "validation_attestation_sha256",
    ):
        if _SHA256.fullmatch(_string(item[key])) is None:
            raise PublisherError("local provenance was invalid")
    if _COMMIT.fullmatch(_string(item["skills_commit"])) is None:
        raise PublisherError("local provenance was invalid")
    if _COMMIT.fullmatch(_string(item["public_commit"])) is None:
        raise PublisherError("local provenance was invalid")
    if (
        item["final_status"] not in _SUCCESSFUL
        or item["static_validation"] != "PASS"
        or item["compiler_validation"] != "PASS"
        or item["initial_review_decision"] not in _REVIEW_DECISIONS
        or (
            item["rereview_decision"] is not None
            and item["rereview_decision"] not in _REVIEW_DECISIONS
        )
        or type(item["correction_count"]) is not int
        or item["correction_count"] not in {0, 1, 2}
    ):
        raise PublisherError("local provenance was invalid")
    final = item["final_status"]
    initial = item["initial_review_decision"]
    rereview = item["rereview_decision"]
    corrections = item["correction_count"]
    coherent = (
        final == FinalStatus.PASS.value
        and (
            (initial == "PASS" and rereview is None and corrections == 0)
            or (
                initial == "CHANGES_REQUIRED"
                and rereview == "PASS"
                and corrections == 1
            )
        )
    ) or (
        final == FinalStatus.REVIEWED_WITH_FINAL_CORRECTIONS.value
        and initial == "CHANGES_REQUIRED"
        and rereview == "CHANGES_REQUIRED"
        and corrections == 2
    )
    if not coherent:
        raise PublisherError("local provenance was invalid")
    return item


def _load_provenance(path: Path) -> tuple[dict[str, Any], bytes]:
    try:
        metadata = os.stat(path, follow_symlinks=False)
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_nlink != 1
            or metadata.st_size > _MAX_PROVENANCE_BYTES
        ):
            raise OSError
        body = path.read_bytes()
        value = json.loads(body)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        raise PublisherError("local provenance was invalid") from None
    validated = _validate_provenance(value)
    canonical = (
        json.dumps(validated, sort_keys=True, indent=2, ensure_ascii=False).encode(
            "utf-8"
        )
        + b"\n"
    )
    if body != canonical:
        raise PublisherError("local provenance was invalid")
    return validated, body


def _regular_directory(path: Path) -> bool:
    try:
        return stat.S_ISDIR(os.stat(path, follow_symlinks=False).st_mode)
    except OSError:
        return False


def _regular_file(path: Path) -> bool:
    try:
        metadata = os.stat(path, follow_symlinks=False)
        return stat.S_ISREG(metadata.st_mode) and metadata.st_nlink == 1
    except OSError:
        return False


def _names(path: Path) -> set[str]:
    try:
        return {item.name for item in os.scandir(path)}
    except OSError:
        raise PublisherError("assembled repository layout was invalid") from None


def _validate_assembled(
    root: Path,
    slug: str,
    state: TaskState,
    manifest: AssemblyManifest,
    *,
    bind_manifest_root: bool = True,
) -> tuple[dict[str, Any], bytes]:
    absolute = root.absolute()
    if (
        type(manifest) is not AssemblyManifest
        or manifest.slug != slug
        or (bind_manifest_root and manifest.repository_root != absolute)
        or not isinstance(manifest.task_tree_sha256, str)
        or _SHA256.fullmatch(manifest.task_tree_sha256) is None
        or not isinstance(manifest.validator_tree_sha256, str)
        or _SHA256.fullmatch(manifest.validator_tree_sha256) is None
        or not isinstance(manifest.runner_tree_sha256, str)
        or _SHA256.fullmatch(manifest.runner_tree_sha256) is None
        or not isinstance(manifest.harness_tree_sha256, str)
        or _SHA256.fullmatch(manifest.harness_tree_sha256) is None
        or not isinstance(manifest.readme_bytes, bytes)
        or not isinstance(manifest.provenance_bytes, bytes)
    ):
        raise PublisherError("trusted assembly manifest was invalid")
    try:
        skill_hashes = manifest_skill_hashes(manifest)
    except GeneratedTreeError:
        raise PublisherError("trusted assembly manifest was invalid") from None
    if not _regular_directory(absolute):
        raise PublisherError("assembled repository layout was invalid")
    expected_top = {
        slug,
        "RSI-Harness",
        ".agents",
        ".claude",
        ".rsi",
        "README.md",
    }
    if _names(absolute) != expected_top:
        raise PublisherError("assembled repository layout was invalid")
    if not _regular_file(absolute / "README.md"):
        raise PublisherError("assembled repository layout was invalid")
    try:
        if (absolute / "README.md").read_bytes() != manifest.readme_bytes:
            raise PublisherError("assembled README did not match trusted assembly")
    except OSError:
        raise PublisherError("assembled repository layout was invalid") from None
    for directory in (
        absolute / slug,
        absolute / ".agents",
        absolute / ".agents/skills",
        *(absolute / ".agents/skills" / name for name in skill_hashes),
        absolute / "RSI-Harness",
        absolute / ".claude",
        absolute / ".rsi",
    ):
        if not _regular_directory(directory):
            raise PublisherError("assembled repository layout was invalid")
    if (
        _names(absolute / ".agents") != {"skills"}
        or _names(absolute / ".agents/skills") != set(skill_hashes)
        or _names(absolute / ".claude") != {"skills"}
        or _names(absolute / ".rsi") != {"provenance.json"}
        or any(
            not _regular_file(absolute / ".agents/skills" / name / "SKILL.md")
            for name in skill_hashes
        )
        or not _regular_file(absolute / "RSI-Harness/pyproject.toml")
        or not _regular_file(absolute / "RSI-Harness/uv.lock")
        or not _regular_file(absolute / "RSI-Harness/logs/runs/.gitkeep")
        or _names(absolute / "RSI-Harness/logs/runs") != {".gitkeep"}
        or (absolute / "RSI-Harness/.venv").exists()
    ):
        raise PublisherError("assembled repository layout was invalid")
    compatibility = absolute / ".claude/skills"
    try:
        if not compatibility.is_symlink() or os.readlink(compatibility) != "../.agents/skills":
            raise PublisherError("assembled repository layout was invalid")
    except OSError:
        raise PublisherError("assembled repository layout was invalid") from None
    required = (
        "task.toml",
        "instruction.md",
        "README.md",
        "environment/Dockerfile",
        "tests/test.sh",
        "solution/solve.sh",
    )
    if any(not _regular_file(absolute / slug / relative) for relative in required):
        raise PublisherError("assembled repository layout was invalid")
    try:
        actual_hash = task_tree_hash(absolute / slug)
        actual_skill_hashes = {
            name: task_tree_hash(absolute / ".agents/skills" / name)
            for name in skill_hashes
        }
        harness_hash = task_tree_hash(absolute / "RSI-Harness")
    except GeneratedTreeError:
        raise PublisherError("assembled repository layout was invalid") from None
    provenance, provenance_bytes = _load_provenance(
        absolute / ".rsi/provenance.json"
    )
    if (
        provenance["task_tree_sha256"] != actual_hash
        or actual_hash != manifest.task_tree_sha256
        or actual_skill_hashes != skill_hashes
        or harness_hash != manifest.harness_tree_sha256
        or provenance_bytes != manifest.provenance_bytes
        or provenance["schema"] != manifest.schema
        or (
            manifest.schema in {2, 3}
            and provenance["bundle_hashes"]
            != {
                **skill_hashes,
                "RSI-Harness": manifest.harness_tree_sha256,
            }
        )
    ):
        raise PublisherError("local provenance did not match the assembled task")
    try:
        TaskState.from_dict(state.to_dict())
    except (AttributeError, TypeError, ValueError):
        raise PublisherError("publication State was invalid") from None
    if (
        state.phase not in {Phase.PUBLISHING, Phase.PUBLISHED}
        or state.result is None
        or state.result.value != provenance["final_status"]
        or state.source.discussion_number
        != provenance["source"]["discussion_number"]
        or state.source.discussion_node_id
        != provenance["source"]["discussion_node_id"]
        or state.source.discussion_url != canonical_discussion_url(
            provenance["source"]["discussion_url"], provenance["source"]["discussion_number"]
        )
        or state.proposal.sha256 != provenance["proposal_sha256"]
        or state.confirmation.sha256 != provenance["confirmation_sha256"]
        or state.skills.commit != provenance["skills_commit"]
        or state.public.commit != provenance["public_commit"]
    ):
        raise PublisherError("publication State did not match local provenance")
    return provenance, provenance_bytes


class Publisher:
    def __init__(
        self,
        token: str,
        *,
        reserve_repository: ReserveRepository,
        http: HTTPTransport | None = None,
        runner: PublishRunner | None = None,
        api_url: str = "https://api.github.com",
    ) -> None:
        if not isinstance(token, str) or not token:
            raise ValueError("a publication token is required")
        if not callable(reserve_repository):
            raise TypeError("a State reservation callback is required")
        self._token = token
        self._reserve_repository = reserve_repository
        self._http = http or _UrllibTransport()
        self._runner = runner or _subprocess_runner
        self._api_url = api_url.rstrip("/")

    def reserve(
        self,
        repository_root: str | Path,
        slug: str,
        state: TaskState,
        *,
        manifest: AssemblyManifest,
    ) -> RepositoryReservation:
        try:
            name = repository_name(slug, state.source.discussion_number)
            _validate_assembled(Path(repository_root), slug, state, manifest)
            key = publication_key(state, slug, manifest.task_tree_sha256)
        except (AttributeError, TypeError, ValueError, PublisherError):
            raise PublisherError("publication reservation inputs were invalid") from None
        if state.phase is not Phase.PUBLISHING or any(
            value is not None
            for value in (
                state.publication.repository_name,
                state.publication.repository_id,
                state.publication.repository_url,
                state.publication.task_tree_sha256,
            )
        ):
            raise PublisherError("publication State was not awaiting reservation")
        description = f"RSI Task Factory reservation {key}"
        repository = self._get_repository(name)
        created = False
        if repository is None:
            repository, created = self._create_or_observe(name, description=description)
        if repository.description != description or (
            not created and not self._is_empty(repository, name)
        ):
            raise PublisherError("existing repository reservation did not match")
        reservation = RepositoryReservation(
            1,
            name,
            repository.repository_id,
            repository.url,
            manifest.task_tree_sha256,
            key,
        )
        reservation.validate()
        return reservation

    def complete(
        self,
        repository_root: str | Path,
        slug: str,
        state: TaskState,
        *,
        manifest: AssemblyManifest,
    ) -> PublishedRepository:
        root = Path(repository_root)
        _, provenance_bytes = _validate_assembled(root, slug, state, manifest)
        name = repository_name(slug, state.source.discussion_number)
        key = publication_key(state, slug, manifest.task_tree_sha256)
        description = f"RSI Task Factory reservation {key}"
        repository = self._get_repository(name)
        if (
            repository is None
            or repository.repository_id != state.publication.repository_id
            or repository.url != state.publication.repository_url
            or repository.description != description
            or state.publication.task_tree_sha256 != manifest.task_tree_sha256
        ):
            raise PublisherError("durable repository reservation did not match")
        remote_provenance = self._remote_provenance(name)
        pushed = False
        if remote_provenance is None:
            if not self._is_empty(repository, name):
                raise PublisherError("reserved repository was not empty")
            self._push_content(root, repository.clone_url, slug, state, manifest)
            pushed = True
            after = self._get_repository(name)
            if after is None or after.repository_id != repository.repository_id:
                raise PublisherError("published repository identity could not be verified")
            remote_provenance = self._remote_provenance(name)
        if remote_provenance != provenance_bytes:
            raise PublisherError("published provenance could not be verified")
        self._add_collaborator(name, state.source.author_login)
        team_access = self._add_team(name)
        return PublishedRepository(name, repository.repository_id, repository.url, False, pushed, team_access)

    def publish(
        self,
        repository_root: str | Path,
        slug: str,
        state: TaskState,
        *,
        manifest: AssemblyManifest,
    ) -> PublishedRepository:
        try:
            name = repository_name(slug, state.source.discussion_number)
        except (AttributeError, TypeError, ValueError):
            raise PublisherError("publication State or repository name was invalid") from None
        if _LOGIN.fullmatch(state.source.author_login) is None:
            raise PublisherError("publication author login was invalid")
        root = Path(repository_root)
        provenance, provenance_bytes = _validate_assembled(
            root, slug, state, manifest
        )
        expected_url = f"https://github.com/{_ORGANIZATION}/{name}"
        publication_values = (
            state.publication.repository_name,
            state.publication.repository_id,
            state.publication.repository_url,
            state.publication.task_tree_sha256,
        )
        if any(value is None for value in publication_values) and not all(
            value is None for value in publication_values
        ):
            raise PublisherError("State repository reservation was invalid")
        expected_id = state.publication.repository_id
        if expected_id is not None and (
            not isinstance(expected_id, str)
            or _REPOSITORY_ID.fullmatch(expected_id) is None
        ):
            raise PublisherError("State repository reservation was invalid")

        fetched = self._get_repository(name)
        created = False
        if fetched is None:
            if expected_id is not None:
                raise PublisherError("the State-reserved repository could not be found")
            fetched, created = self._create_or_observe(name)
        if expected_id is not None and fetched.repository_id != expected_id:
            raise PublisherError("existing repository ID did not match State")

        remote_provenance = self._remote_provenance(name)
        if remote_provenance is not None:
            if remote_provenance != provenance_bytes:
                raise PublisherError(
                    "existing repository is not owned by this task publication"
                )
            if not self._reserved_by_state(
                state,
                name=name,
                repository_id=fetched.repository_id,
                url=expected_url,
                task_hash=provenance["task_tree_sha256"],
            ):
                if any(value is not None for value in publication_values):
                    raise PublisherError("State repository reservation did not match")
                self._reserve(
                    name,
                    fetched.repository_id,
                    fetched.url,
                    provenance["task_tree_sha256"],
                )
            self._add_collaborator(name, state.source.author_login)
            team_access = self._add_team(name)
            return PublishedRepository(
                name, fetched.repository_id, fetched.url, created=False, pushed=False, team_access=team_access
            )

        if not self._is_empty(fetched, name):
            raise PublisherError(
                "existing repository is not owned by this task publication"
            )

        if created:
            self._reserve(
                name,
                fetched.repository_id,
                fetched.url,
                provenance["task_tree_sha256"],
            )
        elif not self._reserved_by_state(
            state,
            name=name,
            repository_id=fetched.repository_id,
            url=expected_url,
            task_hash=provenance["task_tree_sha256"],
        ):
            raise PublisherError("empty repository is not reserved by this State")

        self._push_content(root, fetched.clone_url, slug, state, manifest)
        after = self._get_repository(name)
        if after is None or after.repository_id != fetched.repository_id:
            raise PublisherError("published repository identity could not be verified")
        if self._remote_provenance(name) != provenance_bytes:
            raise PublisherError("published provenance could not be verified")
        self._add_collaborator(name, state.source.author_login)
        team_access = self._add_team(name)
        return PublishedRepository(
            name, fetched.repository_id, fetched.url, created=created, pushed=True, team_access=team_access
        )

    def _reserve(
        self,
        name: str,
        repository_id: str,
        url: str,
        task_hash: str,
    ) -> None:
        try:
            self._reserve_repository(name, repository_id, url, task_hash)
        except Exception:  # noqa: BLE001 - callback content is private and untrusted
            raise PublisherError("State repository reservation failed") from None

    def _reserved_by_state(
        self,
        state: TaskState,
        *,
        name: str,
        repository_id: str,
        url: str,
        task_hash: str,
    ) -> bool:
        publication = state.publication
        return (
            publication.repository_name == name
            and publication.repository_id == repository_id
            and publication.repository_url == url
            and publication.task_tree_sha256 == task_hash
        )

    def _request(
        self,
        method: str,
        path: str,
        value: dict[str, object] | None,
        *,
        allowed: frozenset[int],
    ) -> tuple[int, object | None]:
        def request() -> tuple[int, object | None]:
            return self._request_once(method, path, value, allowed=allowed)

        # Creation/collaborator mutations reconcile observations at their caller.
        return retry_call(request) if method == "GET" else request()

    def _request_once(
        self, method: str, path: str, value: dict[str, object] | None,
        *, allowed: frozenset[int],
    ) -> tuple[int, object | None]:
        body = (
            None
            if value is None
            else json.dumps(value, separators=(",", ":")).encode("utf-8")
        )
        headers = {
            "Accept": "application/vnd.github+json",
            "Authorization": "Bearer " + self._token,
            "X-GitHub-Api-Version": API_VERSION,
            "User-Agent": "rsi-discussion-task-publisher",
        }
        if body is not None:
            headers["Content-Type"] = "application/json"
        try:
            response = self._http.request(
                method=method,
                url=self._api_url + path,
                headers=headers,
                body=body,
            )
        except Exception as error:  # noqa: BLE001 - sanitize every transport exception
            transient = transport_error(error, operation="publication.rest." + method.lower())
            if transient is not None:
                raise transient from None
            raise PublicationOperationError(
                "GitHub publication request could not be completed",
                operation="publication.rest." + method.lower(),
            ) from None
        if isinstance(response, HTTPResponse):
            transient = transient_http_error(response.status, response.headers, response.body, operation="publication.rest." + method.lower())
            if transient is not None:
                raise transient
        if (
            not isinstance(response, HTTPResponse)
            or type(response.status) is not int
            or response.status not in allowed
        ):
            raise PublicationOperationError(
                "GitHub publication request failed",
                operation="publication.rest." + method.lower(),
                status=response.status if isinstance(response, HTTPResponse) else None,
            )
        if response.status in {204, 404, 409, 422}:
            return response.status, None
        try:
            return response.status, json.loads(response.body)
        except (TypeError, UnicodeDecodeError, json.JSONDecodeError):
            raise PublisherError("GitHub publication response was malformed") from None

    def _get_repository(self, name: str) -> _Repository | None:
        status, value = self._request(
            "GET",
            f"/repos/{_ORGANIZATION}/{name}",
            None,
            allowed=frozenset({200, 404}),
        )
        if status == 404:
            return None
        return self._repository(value, name)

    def _create_or_observe(
        self, name: str, *, description: str | None = None
    ) -> tuple[_Repository, bool]:
        uncertain = False

        def attempt() -> tuple[_Repository, bool]:
            nonlocal uncertain
            if uncertain:
                observed = self._get_repository(name)
                if observed is not None:
                    return observed, False
            try:
                return self._create_or_observe_once(name, description=description)
            except GitHubTransientError:
                uncertain = True
                raise

        return retry_call(attempt)

    def _create_or_observe_once(
        self, name: str, *, description: str | None = None
    ) -> tuple[_Repository, bool]:
        request: dict[str, object] = {"name": name, "private": True, "auto_init": False}
        if description is not None:
            request["description"] = description
        status, value = self._request(
            "POST",
            f"/orgs/{_ORGANIZATION}/repos",
            request,
            allowed=frozenset({201, 422}),
        )
        if status == 201:
            repository = self._repository(value, name)
            if repository.size != 0:
                raise PublisherError("new repository was not empty")
            return repository, True
        repository = self._get_repository(name)
        if repository is None:
            raise PublisherError("repository create race could not be reconciled")
        return repository, False

    def _repository(self, value: object, name: str) -> _Repository:
        try:
            if not isinstance(value, dict):
                raise TypeError
            repository_id = value["id"]
            size = value["size"]
            owner = value["owner"]
            if (
                type(repository_id) is not int
                or repository_id < 1
                or type(size) is not int
                or size < 0
                or not isinstance(owner, dict)
                or owner.get("login") != _ORGANIZATION
                or value.get("name") != name
                or value.get("full_name") != f"{_ORGANIZATION}/{name}"
                or value.get("private") is not True
                or value.get("visibility") != "private"
                or value.get("default_branch") != "main"
                or value.get("html_url")
                != f"https://github.com/{_ORGANIZATION}/{name}"
                or value.get("clone_url")
                != f"https://github.com/{_ORGANIZATION}/{name}.git"
                or value.get("description") is not None
                and not isinstance(value.get("description"), str)
            ):
                raise ValueError
        except (KeyError, TypeError, ValueError):
            raise PublisherError("repository metadata was invalid") from None
        return _Repository(
            name=name,
            repository_id=str(repository_id),
            url=value["html_url"],
            clone_url=value["clone_url"],
            size=size,
            description=value.get("description"),
        )

    def _remote_provenance(self, name: str) -> bytes | None:
        status, value = self._request(
            "GET",
            f"/repos/{_ORGANIZATION}/{name}/contents/.rsi/provenance.json?ref=main",
            None,
            allowed=frozenset({200, 404}),
        )
        if status == 404:
            return None
        try:
            if (
                not isinstance(value, dict)
                or value.get("type") != "file"
                or value.get("name") != "provenance.json"
                or value.get("path") != ".rsi/provenance.json"
                or value.get("encoding") != "base64"
                or _COMMIT.fullmatch(value.get("sha", "")) is None
                or not isinstance(value.get("content"), str)
            ):
                raise ValueError
            body = _decode_github_base64(value["content"])
            if len(body) > _MAX_PROVENANCE_BYTES:
                raise ValueError
            parsed = json.loads(body)
            _validate_provenance(parsed)
            canonical = (
                json.dumps(parsed, sort_keys=True, indent=2, ensure_ascii=False).encode(
                    "utf-8"
                )
                + b"\n"
            )
            if body != canonical:
                raise ValueError
            return body
        except (
            TypeError,
            ValueError,
            UnicodeDecodeError,
            json.JSONDecodeError,
            binascii.Error,
            PublisherError,
        ):
            raise PublisherError("remote provenance response was invalid") from None

    def _is_empty(self, repository: _Repository, name: str) -> bool:
        if repository.size != 0:
            return False
        status, value = self._request(
            "GET",
            f"/repos/{_ORGANIZATION}/{name}/git/ref/heads/main",
            None,
            allowed=frozenset({200, 404, 409}),
        )
        if status == 200:
            if (
                not isinstance(value, dict)
                or value.get("ref") != "refs/heads/main"
                or not isinstance(value.get("object"), dict)
                or value["object"].get("type") != "commit"
                or _COMMIT.fullmatch(value["object"].get("sha", "")) is None
            ):
                raise PublisherError("repository default branch response was invalid")
            return False
        if status == 409:
            return True
        if status != 404:
            raise PublisherError("repository emptiness could not be proven")
        for namespace in ("heads", "tags"):
            _, refs = self._request(
                "GET",
                f"/repos/{_ORGANIZATION}/{name}/git/matching-refs/{namespace}/",
                None,
                allowed=frozenset({200}),
            )
            if not isinstance(refs, list):
                raise PublisherError("repository reference response was invalid")
            if refs:
                return False
        return True

    def _add_collaborator(self, name: str, author: str) -> None:
        uncertain = False

        def attempt() -> None:
            nonlocal uncertain
            if uncertain and self._collaborator_present(name, author):
                return
            try:
                self._add_collaborator_once(name, author)
            except GitHubTransientError:
                uncertain = True
                raise

        retry_call(attempt)

    def _collaborator_present(self, name: str, author: str) -> bool:
        status, value = self._request(
            "GET", f"/repos/{_ORGANIZATION}/{name}/collaborators/{author}/permission",
            None, allowed=frozenset({200, 404}),
        )
        if status == 200 and isinstance(value, dict) and value.get("permission") in {"admin", "maintain", "push", "write"}:
            return True
        for page in range(1, 1001):
            _, invitations = self._request(
                "GET", f"/repos/{_ORGANIZATION}/{name}/invitations?per_page=100&page={page}",
                None, allowed=frozenset({200}),
            )
            if not isinstance(invitations, list):
                raise PublisherError("collaborator invitation response was invalid")
            for invitation in invitations:
                if not isinstance(invitation, dict) or not isinstance(invitation.get("invitee"), dict):
                    raise PublisherError("collaborator invitation response was invalid")
                if str(invitation["invitee"].get("login", "")).casefold() == author.casefold() and invitation.get("permissions") in {"write", "maintain", "admin"}:
                    return True
            if len(invitations) < 100:
                return False
        raise PublisherError("collaborator invitation pagination was invalid")

    def _add_collaborator_once(self, name: str, author: str) -> None:
        status, value = self._request(
            "PUT",
            f"/repos/{_ORGANIZATION}/{name}/collaborators/{author}",
            {"permission": "push"},
            allowed=frozenset({201, 204}),
        )
        if status == 201 and (
            not isinstance(value, dict)
            or type(value.get("id")) is not int
            or value["id"] < 1
        ):
            raise PublisherError("collaborator response was invalid")

    def _add_team(self, name: str) -> bool:
        """Give the crowdsourcing team push access to the published repository.

        Reported rather than fatal: 403 or 404 means the Publisher App cannot
        see the team (it needs organization Members read and the target token
        needs permission-members: read), and an owner adds the team by hand.
        The call is idempotent, so a transient failure is simply retried.
        """

        def attempt() -> int:
            status, _ = self._request(
                "PUT",
                f"/orgs/{_ORGANIZATION}/teams/{_TEAM}/repos/{_ORGANIZATION}/{name}",
                {"permission": "push"},
                allowed=frozenset({204, 403, 404}),
            )
            return status

        return retry_call(attempt) == 204

    def _push_content(
        self,
        repository_root: Path,
        clone_url: str,
        slug: str,
        state: TaskState,
        manifest: AssemblyManifest,
    ) -> None:
        # This check intentionally occurs after all remote create/reservation
        # work and immediately before staging from the local source.
        _validate_assembled(repository_root, slug, state, manifest)
        with tempfile.TemporaryDirectory(prefix="rsi-publish-") as temporary_name:
            staging = Path(temporary_name) / "repository"
            try:
                shutil.copytree(repository_root, staging, symlinks=True)
            except (OSError, shutil.Error):
                raise PublisherError("assembled repository could not be staged") from None
            # Revalidate the complete staged layout after the copy, so a source
            # race cannot smuggle an unsafe entry or stale provenance into Git.
            _validate_assembled(
                staging,
                slug,
                state,
                manifest,
                bind_manifest_root=False,
            )

            environment = {
                "PATH": os.environ.get("PATH", os.defpath),
                "LANG": "C.UTF-8",
                "LC_ALL": "C.UTF-8",
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_CONFIG_COUNT": "3",
                "GIT_CONFIG_KEY_0": "init.templateDir",
                "GIT_CONFIG_VALUE_0": "",
                "GIT_CONFIG_KEY_1": "core.hooksPath",
                "GIT_CONFIG_VALUE_1": os.devnull,
                "GIT_CONFIG_KEY_2": "credential.helper",
                "GIT_CONFIG_VALUE_2": "",
                "GIT_AUTHOR_NAME": "RSI Task Worker",
                "GIT_AUTHOR_EMAIL": "task-worker@rsi-index.invalid",
                "GIT_COMMITTER_NAME": "RSI Task Worker",
                "GIT_COMMITTER_EMAIL": "task-worker@rsi-index.invalid",
            }
            self._git(("git", "init", "--initial-branch=main"), staging, environment)
            self._git(("git", "add", "--all"), staging, environment)
            self._git(
                (
                    "git",
                    "commit",
                    "--message",
                    "chore: publish generated task",
                ),
                staging,
                environment,
            )

            descriptor, askpass_name = tempfile.mkstemp(prefix="rsi-publish-askpass-")
            askpass = Path(askpass_name)
            try:
                with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                    handle.write(
                        "#!/bin/sh\n"
                        "case \"$1\" in\n"
                        "  *Username*) printf '%s\\n' \"$RSI_PUBLISH_GIT_USERNAME\" ;;\n"
                        "  *) printf '%s\\n' \"$RSI_PUBLISH_GIT_PASSWORD\" ;;\n"
                        "esac\n"
                    )
                askpass.chmod(0o700)
                push_environment = dict(environment)
                push_environment.update(
                    {
                        "GIT_TERMINAL_PROMPT": "0",
                        "GIT_ASKPASS": str(askpass),
                        "RSI_PUBLISH_GIT_USERNAME": "x-access-token",
                        "RSI_PUBLISH_GIT_PASSWORD": self._token,
                    }
                )
                try:
                    self._git(
                        ("git", "push", "--porcelain", clone_url, "HEAD:refs/heads/main"),
                        staging,
                        push_environment,
                    )
                except PublisherError:
                    # GitHub may have accepted the commit before the client
                    # lost its response. Continue only for the exact staged
                    # commit, never just an existing repository/provenance file.
                    if not self._push_received(staging, clone_url, push_environment):
                        raise
            finally:
                askpass.unlink(missing_ok=True)

    def _push_received(
        self, staging: Path, clone_url: str, environment: Mapping[str, str],
    ) -> bool:
        try:
            head = self._git(("git", "rev-parse", "HEAD"), staging, environment).stdout.strip()
            if _COMMIT.fullmatch(head) is None:
                return False
            remote = self._git(
                ("git", "ls-remote", "--exit-code", clone_url, "refs/heads/main"),
                staging, environment,
            ).stdout.strip()
        except PublisherError:
            return False
        return remote == head + "\trefs/heads/main"

    def _git(
        self,
        argv: Sequence[str],
        cwd: Path,
        environment: Mapping[str, str],
    ) -> CommandResult:
        try:
            result = run_git_with_retry(
                argv[1], lambda: self._runner(argv, cwd=cwd, env=environment),
            )
        except Exception:  # noqa: BLE001 - runner errors may contain private data
            raise PublicationOperationError(
                "publication Git command failed", operation="publication.git." + argv[1],
            ) from None
        if not isinstance(result, CommandResult) or result.returncode != 0:
            raise PublicationOperationError(
                "publication Git command failed", operation="publication.git." + argv[1],
                returncode=result.returncode if isinstance(result, CommandResult) else None,
            )
        return result
