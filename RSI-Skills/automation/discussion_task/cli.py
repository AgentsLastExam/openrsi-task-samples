from __future__ import annotations

from .source import SOURCE

import argparse
import base64
import binascii
import hashlib
import json
import os
import re
import secrets
import stat
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from automation.github_retry import GitHubTransientError, emit_retry_diagnostic
from automation.repository_identity import canonical_discussion_url

from .agent_results import (
    AgentResultError,
    AgentInvocationFailure,
    AssumptionsStatus,
    BlockerKind,
    GenerationResult,
    GenerationStatus,
    ReviewDecision,
    ReviewPass,
    ReviewResult,
    agent_result_feedback,
    derive_final_status,
    effective_review_decision,
    parse_assumptions_result,
    parse_durable_generation_result,
    parse_durable_review_result,
    parse_generation_result,
    parse_review_result,
)
from .commands import (
    parse_task_command,
    reconcile_automatic_pass,
    reconcile_commands,
    validate_reset_trigger,
)
from .generated_tree import (
    AssemblyManifest,
    GeneratedTreeError,
    assemble_repository,
    manifest_skill_hashes,
    preflight_repository_assembly,
    repository_name,
    task_tree_hash,
    validate_generated_tree_hash,
)
from .github_api import Discussion, GitHubClient
from .models import (
    AUTOMATIC_FLOW_BASE_SKILLS_COMMIT,
    Approval,
    CommandKind,
    Confirmation,
    DiscussionComment,
    FinalStatus,
    Phase,
    Publication,
    PublicRevision,
    RunMode,
    Skills,
    Source,
    TaskState,
)
from .proposal import (
    canonical_proposal_hash,
    is_automatic_pass_authority,
    parse_review_marker,
    select_current_approval,
)
from .publication_authority import (
    AuthorityStatus,
    PublicationAuthorityBinding,
    build_publication_authority_binding,
    evaluate_publication_authority,
    trigger_authority_kind,
)
from .publication_state import (
    RepositoryReservation,
    apply_publication_reservation,
    finalize_publication,
    inspect_publication,
    invalidate_publication_authority,
    publication_key,
)
from .publish import (
    PublicationOperationError,
    PublishedRepository,
    Publisher,
    PublisherError,
    _validate_assembled,
)
from .render import (
    PROGRESS_PHASES,
    PublicReplyError,
    render_accepted,
    render_assumption_review,
    render_blocked,
    render_internal_blocked,
    render_progress,
    render_publication,
    render_reconfirm_required,
    render_reset_complete,
    render_reset_denied,
    render_stale_proposal,
    render_status,
    validate_contributor_text,
    validate_public_text,
)
from .state_git import StateGitError, StateRepository

_SOURCE_REPOSITORY = SOURCE.repository
_SOURCE_CATEGORY = SOURCE.category
_SKILLS_REPOSITORY = "OpenRSI-Foundation/RSI-Skills"
_DISCUSSION_APP_TOKEN_ENV = "RSI_DISCUSSION_APP_TOKEN"
_DISCUSSION_BOT_LOGIN_ENV = "RSI_DISCUSSION_BOT_LOGIN"
_PUBLISH_TOKEN_ENV = "RSI_PUBLISH_TOKEN"
_STATE_WRITE_TOKEN_ENV = "RSI_STATE_WRITE_TOKEN"
_ASSUMPTIONS_RESULT_BINDING_NAME = "assumptions-result-binding.json"
_MAX_FILE_BYTES = 2_000_000
_MAX_MANIFEST_BYTES = 4_500_000
_MAX_MANIFEST_MEMBER_BYTES = 2_000_000
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_COMMIT = re.compile(r"[0-9a-f]{40}\Z")
_NODE_ID = re.compile(r"[A-Za-z0-9_-]+\Z")
_GITHUB_LOGIN = re.compile(
    r"[A-Za-z0-9](?:[A-Za-z0-9]|-(?=[A-Za-z0-9])){0,38}\Z"
)
_MANIFEST_KEYS = frozenset(
    {
        "schema",
        "repository_root",
        "slug",
        "task_tree_sha256",
        "validator_tree_sha256",
        "runner_tree_sha256",
        "harness_tree_sha256",
        "readme_base64",
        "provenance_base64",
    }
)
_PREPARATION_KEYS = frozenset(
    {
        "schema",
        "dispatch",
        "state_before",
        "state_before_sha256",
        "candidate_state",
        "plan",
        "confirm_comment_id",
        "comments",
        "viewer_login",
        "authorized_actors",
        "public_input_sha256",
    }
)
_PUBLIC_INPUT_SHA256_KEYS = frozenset({"proposal", "feedback", "comments"})
_DISPATCH_KEYS = frozenset(
    {
        "source_repository",
        "discussion_number",
        "discussion_node_id",
        "triggering_comment_node_id",
        "trigger_kind",
    }
)
_LEGACY_DISPATCH_KEYS = _DISPATCH_KEYS - {"trigger_kind"}
_PLAN_KEYS = frozenset(
    {"mode", "feedback", "processed_comment_ids", "rejected_command_ids"}
)
_COMMENTS_KEYS = frozenset({"schema", "comments"})
_COMMENT_KEYS = frozenset(
    {
        "node_id",
        "body",
        "author_login",
        "author_id",
        "created_at",
        "updated_at",
    }
)
_ACTOR_KEYS = frozenset({"login", "id"})
_REVIEW_LEDGER_KEYS = frozenset(
    {"schema", "initial", "rereview", "final_correction_performed"}
)
_ATTESTATION_KEYS = frozenset(
    {
        "schema",
        "public_commit",
        "task_tree_sha256",
        "generation_result_sha256",
        "initial_review_sha256",
        "rereview_sha256",
        "final_correction_performed",
        "correction_count",
        "validation_report_sha256",
        "validation_exit_code",
        "static_validation",
        "compiler_validation",
    }
)
_ATTESTED_CHECK_KEYS = frozenset({"command", "result"})
_VALIDATION_REPORT_KEYS = frozenset(
    {"ok", "task_dir", "errors", "warnings", "findings", "compiler"}
)
_SCIENCE_REPORT_KEYS = _VALIDATION_REPORT_KEYS | {"profile", "superseded"}
_PUBLIC_SCIENCE_KEYS = frozenset(
    {"profile", "rubric_count", "ids", "judge_library", "sources", "rsi_agent_calls"}
)
_VALIDATION_FINDING_KEYS = frozenset({"severity", "code", "path", "message"})
_VALIDATION_COMPILER_KEYS = frozenset({"status", "detail"})
_REPLY_ARTIFACT_KEYS = frozenset(
    {
        "schema",
        "kind",
        "discussion_node_id",
        "confirmation_version",
        "source_result_sha256",
        "text",
    }
)


class CLIUsageError(ValueError):
    pass


class InvalidInput(ValueError):
    pass


class AuthorizationFailure(RuntimeError):
    pass


class OperationFailure(RuntimeError):
    pass


class _SafeArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        del message
        raise CLIUsageError("invalid arguments")


GitHubClientFactory = Callable[[str], GitHubClient]
PublisherFactory = Callable[[str, Callable[[str, str, str, str], None]], Publisher]
StateRepositoryFactory = Callable[[Path, str], StateRepository]


@dataclass(frozen=True)
class Runtime:
    """Injectable external boundaries; production uses fixed GitHub defaults."""

    environ: Mapping[str, str] | None = None
    github_client_factory: GitHubClientFactory | None = None
    publisher_factory: PublisherFactory | None = None
    state_repository_factory: StateRepositoryFactory | None = None
    private_project_root: Path | None = None

    def environment(self) -> Mapping[str, str]:
        return os.environ if self.environ is None else self.environ

    def github_client(
        self, token: str, *, viewer_login: str | None = None
    ) -> GitHubClient:
        if self.github_client_factory is None:
            return GitHubClient(token, viewer_login=viewer_login)
        try:
            return self.github_client_factory(token)
        except Exception:  # noqa: BLE001 - injected factory failures are untrusted.
            raise OperationFailure("GitHub client construction failed") from None

    def publisher(
        self,
        token: str,
        reserve: Callable[[str, str, str, str], None],
    ) -> Publisher:
        if self.publisher_factory is None:
            return Publisher(token, reserve_repository=reserve)
        try:
            return self.publisher_factory(token, reserve)
        except Exception:  # noqa: BLE001 - injected factory failures are untrusted.
            raise OperationFailure("Publisher construction failed") from None

    def state_repository(self, root: Path, token: str) -> StateRepository:
        if self.state_repository_factory is None:
            return StateRepository(root, token)
        try:
            return self.state_repository_factory(root, token)
        except Exception:  # noqa: BLE001 - injected factory failures are untrusted.
            raise OperationFailure("State repository construction failed") from None

    def project_root(self) -> Path:
        default = Path(__file__).resolve().parents[2]
        return default if self.private_project_root is None else Path(self.private_project_root).resolve()


@dataclass(frozen=True)
class _ReviewInput:
    raw: dict[str, Any]
    result: ReviewResult
    body: bytes


@dataclass(frozen=True)
class _GenerationInputs:
    raw: dict[str, Any]
    result: GenerationResult
    body: bytes
    initial: _ReviewInput | None
    rereview: _ReviewInput | None
    status: FinalStatus


@dataclass(frozen=True)
class _AttestedCheck:
    command: str
    result: str


@dataclass(frozen=True)
class _ValidationAttestation:
    sha256: str
    task_tree_sha256: str | None
    validation_report_sha256: str
    validation_exit_code: int
    static_validation: _AttestedCheck
    compiler_validation: _AttestedCheck
    public_commit: str


def _add_dry_run(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="perform authoritative validation without external or target mutation",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = _SafeArgumentParser(
        prog="python3 -m automation.discussion_task",
        description="private Discussion task worker",
    )
    subcommands = parser.add_subparsers(dest="command", required=True)

    failure_reply = subcommands.add_parser("post-failure", help="report an interrupted workflow")
    failure_reply.add_argument("--dispatch", metavar="PATH")
    failure_reply.add_argument("--workflow-error", metavar="PATH")
    failure_reply.add_argument("--agent-result", metavar="PATH")
    failure_reply.add_argument("--failed-step", default="Workflow setup or execution")
    _add_dry_run(failure_reply)

    prepare = subcommands.add_parser(
        "prepare", help="authoritatively fetch and reconcile a Discussion command"
    )
    prepare.add_argument("--dispatch", required=True, metavar="PATH")
    prepare.add_argument("--state", required=True, metavar="PATH")
    prepare.add_argument("--preparation-out", required=True, metavar="PATH")
    prepare.add_argument("--proposal-out", required=True, metavar="PATH")
    prepare.add_argument("--feedback-out", required=True, metavar="PATH")
    prepare.add_argument("--comments-out", required=True, metavar="PATH")
    prepare.add_argument("--skills-commit", required=True, metavar="SHA")
    prepare.add_argument("--public-commit", required=True, metavar="SHA")
    prepare.add_argument(
        "--materialize-observations", action="store_true",
        help="materialize fresh authoritative observations even for a duplicate NOOP",
    )
    prepare.add_argument(
        "--materialize-local-inputs",
        action="store_true",
        help="with --dry-run, materialize only runner-local assumption inputs",
    )
    _add_dry_run(prepare)

    assumptions = subcommands.add_parser(
        "apply-assumptions", help="apply one strict Stage 1-6 result"
    )
    assumptions.add_argument("--state", required=True, metavar="PATH")
    assumptions.add_argument("--preparation", required=True, metavar="PATH")
    assumptions.add_argument(
        "--expected-preparation-sha256", required=True, metavar="SHA256"
    )
    assumptions.add_argument("--result", required=True, metavar="PATH")
    assumptions.add_argument("--proposal", required=True, metavar="PATH")
    assumptions.add_argument("--feedback", required=True, metavar="PATH")
    assumptions.add_argument("--comments", required=True, metavar="PATH")
    assumptions.add_argument("--output-root", required=True, metavar="PATH")
    assumptions.add_argument("--confirmation-out", required=True, metavar="PATH")
    assumptions.add_argument("--evidence-out", required=True, metavar="PATH")
    assumptions.add_argument("--assumptions-out", required=True, metavar="PATH")
    assumptions.add_argument("--handoff-out", required=True, metavar="PATH")
    assumptions.add_argument("--public-reply-out", required=True, metavar="PATH")
    _add_dry_run(assumptions)

    confirmation = subcommands.add_parser(
        "bind-confirmation", help="bind an eligible confirm to exact review bytes"
    )
    confirmation.add_argument("--state", required=True, metavar="PATH")
    confirmation.add_argument("--preparation", required=True, metavar="PATH")
    confirmation.add_argument(
        "--expected-preparation-sha256", required=True, metavar="SHA256"
    )
    confirmation.add_argument("--confirmation", required=True, metavar="PATH")
    _add_dry_run(confirmation)

    generation = subcommands.add_parser(
        "apply-generation", help="apply strict generation and bounded review results"
    )
    generation.add_argument("--state", required=True, metavar="PATH")
    generation.add_argument("--generation-result", required=True, metavar="PATH")
    generation.add_argument("--initial-review", metavar="PATH")
    generation.add_argument("--rereview", metavar="PATH")
    generation.add_argument("--validation-report", required=True, metavar="PATH")
    generation.add_argument("--validation-attestation", required=True, metavar="PATH")
    generation.add_argument(
        "--expected-validation-attestation-sha256",
        required=True,
        metavar="SHA256",
    )
    generation.add_argument("--final-correction-performed", action="store_true")
    generation.add_argument("--output-root", required=True, metavar="PATH")
    generation.add_argument("--generation-ledger-out", required=True, metavar="PATH")
    generation.add_argument("--review-ledger-out", required=True, metavar="PATH")
    _add_dry_run(generation)

    blocked_reply = subcommands.add_parser(
        "build-blocked-reply",
        help="build a safe typed reply for a completed blocked generation lifecycle",
    )
    blocked_reply.add_argument("--state", required=True, metavar="PATH")
    blocked_reply.add_argument("--generation-result", required=True, metavar="PATH")
    blocked_reply.add_argument("--initial-review", metavar="PATH")
    blocked_reply.add_argument("--rereview", metavar="PATH")
    blocked_reply.add_argument("--validation-report", metavar="PATH")
    blocked_reply.add_argument("--final-correction-performed", action="store_true")
    blocked_reply.add_argument("--output", required=True, metavar="PATH")

    assembly = subcommands.add_parser(
        "assemble-publication", help="assemble and bind a Task 5 publication manifest"
    )
    assembly.add_argument("--state", required=True, metavar="PATH")
    assembly.add_argument("--generation-result", required=True, metavar="PATH")
    assembly.add_argument("--initial-review", required=True, metavar="PATH")
    assembly.add_argument("--rereview", metavar="PATH")
    assembly.add_argument("--validation-report", required=True, metavar="PATH")
    assembly.add_argument("--validation-attestation", required=True, metavar="PATH")
    assembly.add_argument(
        "--expected-validation-attestation-sha256",
        required=True,
        metavar="SHA256",
    )
    assembly.add_argument(
        "--expected-task-tree-sha256", required=True, metavar="SHA256"
    )
    assembly.add_argument("--final-correction-performed", action="store_true")
    assembly.add_argument("--output-root", required=True, metavar="PATH")
    assembly.add_argument("--private-project-root", required=True, metavar="PATH")
    assembly.add_argument("--public-project-root", required=True, metavar="PATH")
    assembly.add_argument("--destination", required=True, metavar="PATH")
    assembly.add_argument("--manifest-out", required=True, metavar="PATH")
    _add_dry_run(assembly)

    publish = subcommands.add_parser(
        "publish", help="publish through the idempotent Task 5 Publisher"
    )
    publish.add_argument("--state", required=True, metavar="PATH")
    publish.add_argument("--manifest", required=True, metavar="PATH")
    _add_dry_run(publish)

    binding = subcommands.add_parser(
        "build-publication-binding",
        help="bind the exact confirmed Discussion authority to protected outputs",
    )
    binding.add_argument("--state", required=True, metavar="PATH")
    binding.add_argument("--comments", required=True, metavar="PATH")
    binding.add_argument("--viewer-login", required=True)
    binding.add_argument("--validation-attestation-sha256", required=True)
    binding.add_argument("--task-tree-sha256", required=True)
    binding.add_argument("--output", required=True, metavar="PATH")

    inspect = subcommands.add_parser(
        "inspect-publication", help="derive a retry action from durable State"
    )
    inspect.add_argument("--state", required=True, metavar="PATH")
    inspect.add_argument("--generation-result", required=True, metavar="PATH")
    inspect.add_argument("--validation-attestation", required=True, metavar="PATH")
    inspect.add_argument("--binding", required=True, metavar="PATH")
    inspect.add_argument("--expected-binding-sha256", required=True)
    inspect.add_argument("--expected-public-commit", required=True)
    inspect.add_argument("--reservation-out", required=True, metavar="PATH")

    preflight = subcommands.add_parser(
        "publication-preflight", help="read-only live publication authorization"
    )
    preflight.add_argument("--proposal-out", metavar="PATH")
    preflight.add_argument("--state", required=True, metavar="PATH")
    preflight.add_argument("--binding", required=True, metavar="PATH")
    preflight.add_argument("--expected-binding-sha256", required=True)
    preflight.add_argument("--expected-public-commit", required=True)
    preflight.add_argument("--expected-validation-attestation-sha256", required=True)
    preflight.add_argument("--expected-task-tree-sha256", required=True)

    invalidate = subcommands.add_parser(
        "invalidate-publication", help="apply a fixed pre-reservation authority failure"
    )
    invalidate.add_argument("--state", required=True, metavar="PATH")
    invalidate.add_argument(
        "--status",
        required=True,
        choices=("STALE_PROPOSAL", "RECONFIRM_REQUIRED", "REVISION_REQUIRED"),
    )

    reserve = subcommands.add_parser(
        "reserve-publication", help="create or observe only the bound empty repository"
    )
    reserve.add_argument("--state", required=True, metavar="PATH")
    reserve.add_argument("--manifest", required=True, metavar="PATH")
    reserve.add_argument("--reservation-out", required=True, metavar="PATH")

    apply_reservation = subcommands.add_parser(
        "apply-publication-reservation", help="apply one exact reservation to local State"
    )
    apply_reservation.add_argument("--state", required=True, metavar="PATH")
    apply_reservation.add_argument("--reservation", required=True, metavar="PATH")
    apply_reservation.add_argument("--expected-reservation-sha256", required=True)
    apply_reservation.add_argument("--slug", required=True)

    complete = subcommands.add_parser(
        "complete-publication", help="push content and grant access for a durable reservation"
    )
    complete.add_argument("--state", required=True, metavar="PATH")
    complete.add_argument("--manifest", required=True, metavar="PATH")
    complete.add_argument("--reservation", required=True, metavar="PATH")
    complete.add_argument("--expected-reservation-sha256", required=True)

    finalize = subcommands.add_parser(
        "finalize-publication", help="mark a completed durable reservation PUBLISHED"
    )
    finalize.add_argument("--state", required=True, metavar="PATH")
    finalize.add_argument("--reservation", required=True, metavar="PATH")
    finalize.add_argument("--expected-reservation-sha256", required=True)
    finalize.add_argument("--slug", required=True)

    reply = subcommands.add_parser(
        "post-reply", help="render and idempotently upsert one safe Discussion reply"
    )
    reply.add_argument("--state", metavar="PATH")
    reply.add_argument("--comments", metavar="PATH")
    reply.add_argument("--preparation", metavar="PATH")
    reply.add_argument("--expected-preparation-sha256", metavar="SHA256")
    reply.add_argument(
        "--kind",
        required=True,
        choices=(
            "accepted",
            "assumption-review",
            "reconfirm-required",
            "stale-proposal",
            "blocked",
            "internal-blocked",
            "progress",
            "status",
            "publication",
        ),
    )
    reply.add_argument("--progress", choices=PROGRESS_PHASES)
    reply.add_argument("--agent-result", metavar="PATH")
    reply.add_argument("--reply-artifact", metavar="PATH")
    reply.add_argument("--expected-reply-artifact-sha256", metavar="SHA256")
    _add_dry_run(reply)

    reset = subcommands.add_parser(
        "reset", help="remove one unpublished private State branch and preserve Discussion history"
    )
    reset.add_argument("--dispatch", required=True, metavar="PATH")
    reset.add_argument("--state-root", required=True, metavar="PATH")
    return parser


class _DuplicateKey(ValueError):
    pass


def _object_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise _DuplicateKey
        result[key] = value
    return result


def _reject_constant(value: str) -> None:
    del value
    raise ValueError


def _explicit_path(value: object, *, may_not_exist: bool = False) -> Path:
    if type(value) is not str or not value or "\x00" in value:
        raise InvalidInput("invalid path")
    raw = Path(value)
    if not raw.is_absolute() or ".." in raw.parts:
        raise InvalidInput("path must be explicit and traversal-free")
    current = Path(raw.anchor)
    parts = raw.parts[1:]
    for index, part in enumerate(parts):
        current /= part
        try:
            metadata = os.stat(current, follow_symlinks=False)
        except FileNotFoundError:
            if may_not_exist and index == len(parts) - 1:
                break
            raise InvalidInput("path does not exist") from None
        except OSError:
            raise InvalidInput("path could not be inspected") from None
        if stat.S_ISLNK(metadata.st_mode):
            raise InvalidInput("path may not traverse a symlink")
        if index < len(parts) - 1 and not stat.S_ISDIR(metadata.st_mode):
            raise InvalidInput("path parent is not a directory")
    return raw


def _path_value(value: object) -> Path:
    if type(value) is not str or not value or "\x00" in value:
        raise InvalidInput("invalid path")
    path = Path(value)
    if not path.is_absolute() or ".." in path.parts or path.name in {"", ".", ".."}:
        raise InvalidInput("path must be explicit and traversal-free")
    return path


def _metadata_signature(metadata: os.stat_result) -> tuple[int, ...]:
    return (
        metadata.st_dev,
        metadata.st_ino,
        metadata.st_mode,
        metadata.st_nlink,
        metadata.st_size,
        metadata.st_mtime_ns,
        metadata.st_ctime_ns,
    )


def _open_anchored_directory(path: Path) -> int:
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    descriptor = -1
    try:
        descriptor = os.open(path.anchor, flags)
        for part in path.parts[1:]:
            next_descriptor = os.open(part, flags, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = next_descriptor
        metadata = os.fstat(descriptor)
        current = os.stat(path, follow_symlinks=False)
        if (
            not stat.S_ISDIR(metadata.st_mode)
            or _metadata_signature(metadata) != _metadata_signature(current)
        ):
            raise OSError
        return descriptor
    except OSError:
        if descriptor >= 0:
            os.close(descriptor)
        raise InvalidInput("path parent was invalid") from None


def _anchored_parent(value: object) -> tuple[Path, int]:
    path = _path_value(value)
    return path, _open_anchored_directory(path.parent)


def _directory_is_bound(descriptor: int, path: Path) -> bool:
    try:
        opened = os.fstat(descriptor)
        current = os.stat(path, follow_symlinks=False)
    except OSError:
        return False
    return (
        stat.S_ISDIR(opened.st_mode)
        and _metadata_signature(opened) == _metadata_signature(current)
    )


def _read_from_parent(
    parent_descriptor: int,
    name: str,
    *,
    maximum: int,
) -> bytes:
    descriptor = -1
    try:
        before = os.stat(name, dir_fd=parent_descriptor, follow_symlinks=False)
        if (
            not stat.S_ISREG(before.st_mode)
            or before.st_nlink != 1
            or before.st_size > maximum
        ):
            raise OSError
        descriptor = os.open(
            name,
            os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC,
            dir_fd=parent_descriptor,
        )
        opened = os.fstat(descriptor)
        if _metadata_signature(before) != _metadata_signature(opened):
            raise OSError
        chunks: list[bytes] = []
        length = 0
        while length <= maximum:
            chunk = os.read(descriptor, min(65_536, maximum + 1 - length))
            if not chunk:
                break
            chunks.append(chunk)
            length += len(chunk)
        after = os.fstat(descriptor)
        current = os.stat(name, dir_fd=parent_descriptor, follow_symlinks=False)
        if (
            length > maximum
            or _metadata_signature(opened) != _metadata_signature(after)
            or _metadata_signature(after) != _metadata_signature(current)
        ):
            raise OSError
        return b"".join(chunks)
    finally:
        if descriptor >= 0:
            os.close(descriptor)


def _read_bytes(value: object, *, maximum: int = _MAX_FILE_BYTES) -> tuple[Path, bytes]:
    path, parent_descriptor = _anchored_parent(value)
    try:
        body = _read_from_parent(parent_descriptor, path.name, maximum=maximum)
        if not _directory_is_bound(parent_descriptor, path.parent):
            raise OSError
    except OSError:
        raise InvalidInput("input file was invalid") from None
    finally:
        os.close(parent_descriptor)
    return path, body


def _decode_json(body: bytes) -> Any:
    try:
        return json.loads(
            body.decode("utf-8"),
            object_pairs_hook=_object_pairs,
            parse_constant=_reject_constant,
        )
    except (TypeError, ValueError, UnicodeError):
        raise InvalidInput("JSON input was invalid") from None


def _read_json(value: object, *, maximum: int = _MAX_FILE_BYTES) -> Any:
    return _decode_json(_read_bytes(value, maximum=maximum)[1])


def _exact(value: object, keys: frozenset[str], field: str) -> dict[str, Any]:
    if type(value) is not dict or set(value) != keys:
        raise InvalidInput(f"invalid {field}")
    return value


def _string(value: object, field: str, *, allow_empty: bool = False) -> str:
    if type(value) is not str or (not allow_empty and not value):
        raise InvalidInput(f"invalid {field}")
    try:
        value.encode("utf-8")
    except UnicodeError:
        raise InvalidInput(f"invalid {field}") from None
    return value


def _positive_int(value: object, field: str) -> int:
    if type(value) is not int or value < 1:
        raise InvalidInput(f"invalid {field}")
    return value


def _string_list(value: object, field: str, *, unique: bool = True) -> list[str]:
    if type(value) is not list or len(value) > 1_000:
        raise InvalidInput(f"invalid {field}")
    result = [_string(item, field) for item in value]
    if unique and len(result) != len(set(result)):
        raise InvalidInput(f"duplicate {field}")
    return result


def _json_bytes(value: object) -> bytes:
    try:
        return (
            json.dumps(value, sort_keys=True, indent=2, ensure_ascii=False).encode("utf-8")
            + b"\n"
        )
    except (TypeError, ValueError, UnicodeError):
        raise InvalidInput("output object was invalid") from None


def _canonical_hash(value: object) -> str:
    try:
        body = json.dumps(
            value,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")
    except (TypeError, ValueError, UnicodeError):
        raise InvalidInput("object could not be bound") from None
    return hashlib.sha256(body).hexdigest()


def _output_metadata(parent_descriptor: int, name: str) -> os.stat_result | None:
    try:
        metadata = os.stat(name, dir_fd=parent_descriptor, follow_symlinks=False)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
        raise InvalidInput("output path was invalid")
    return metadata


def _preflight_output_identity(
    value: object,
) -> tuple[Path, tuple[int, int, str]]:
    path, parent_descriptor = _anchored_parent(value)
    try:
        _output_metadata(parent_descriptor, path.name)
        parent = os.fstat(parent_descriptor)
        if not _directory_is_bound(parent_descriptor, path.parent):
            raise InvalidInput("output parent was invalid")
        return path, (parent.st_dev, parent.st_ino, path.name)
    finally:
        os.close(parent_descriptor)


def _preflight_output(value: object) -> Path:
    return _preflight_output_identity(value)[0]


def _write_all(descriptor: int, body: bytes) -> None:
    offset = 0
    while offset < len(body):
        written = os.write(descriptor, body[offset:])
        if written < 1:
            raise OSError
        offset += written


def _atomic_write(value: object, body: bytes) -> bool:
    path, parent_descriptor = _anchored_parent(value)
    descriptor = -1
    temporary_name: str | None = None
    try:
        original = _output_metadata(parent_descriptor, path.name)
        if original is not None:
            existing = _read_from_parent(
                parent_descriptor,
                path.name,
                maximum=max(len(body), _MAX_MANIFEST_BYTES),
            )
            if existing == body:
                if not _directory_is_bound(parent_descriptor, path.parent):
                    raise OSError
                return False
        for _ in range(32):
            temporary_name = f".rsi-cli-{secrets.token_hex(16)}"
            try:
                descriptor = os.open(
                    temporary_name,
                    os.O_WRONLY
                    | os.O_CREAT
                    | os.O_EXCL
                    | os.O_NOFOLLOW
                    | os.O_CLOEXEC,
                    0o600,
                    dir_fd=parent_descriptor,
                )
                break
            except FileExistsError:
                temporary_name = None
        if descriptor < 0 or temporary_name is None:
            raise OSError
        _write_all(descriptor, body)
        os.fsync(descriptor)
        written = os.fstat(descriptor)
        if (
            not stat.S_ISREG(written.st_mode)
            or written.st_nlink != 1
            or written.st_size != len(body)
        ):
            raise OSError
        os.close(descriptor)
        descriptor = -1
        if not _directory_is_bound(parent_descriptor, path.parent):
            raise OSError
        current = _output_metadata(parent_descriptor, path.name)
        if (original is None) != (current is None) or (
            original is not None
            and current is not None
            and _metadata_signature(original) != _metadata_signature(current)
        ):
            raise OSError
        os.rename(
            temporary_name,
            path.name,
            src_dir_fd=parent_descriptor,
            dst_dir_fd=parent_descriptor,
        )
        temporary_name = None
        if not _directory_is_bound(parent_descriptor, path.parent):
            raise OSError
        installed = _read_from_parent(
            parent_descriptor,
            path.name,
            maximum=max(len(body), _MAX_MANIFEST_BYTES),
        )
        if installed != body:
            raise OSError
        os.fsync(parent_descriptor)
        if not _directory_is_bound(parent_descriptor, path.parent):
            raise OSError
        return True
    except InvalidInput:
        raise
    except OSError:
        raise OperationFailure("atomic output failed") from None
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        if temporary_name is not None:
            try:
                os.unlink(temporary_name, dir_fd=parent_descriptor)
            except OSError:
                pass
        os.close(parent_descriptor)


def _atomic_remove(value: object) -> bool:
    path, parent_descriptor = _anchored_parent(value)
    try:
        original = _output_metadata(parent_descriptor, path.name)
        if original is None:
            if not _directory_is_bound(parent_descriptor, path.parent):
                raise OSError
            return False
        if not _directory_is_bound(parent_descriptor, path.parent):
            raise OSError
        current = _output_metadata(parent_descriptor, path.name)
        if current is None or _metadata_signature(original) != _metadata_signature(
            current
        ):
            raise OSError
        os.unlink(path.name, dir_fd=parent_descriptor)
        os.fsync(parent_descriptor)
        if (
            _output_metadata(parent_descriptor, path.name) is not None
            or not _directory_is_bound(parent_descriptor, path.parent)
        ):
            raise OSError
        return True
    except InvalidInput:
        raise
    except OSError:
        raise OperationFailure("atomic output removal failed") from None
    finally:
        os.close(parent_descriptor)


def _write_state(path: object, state: TaskState) -> bool:
    return _atomic_write(path, _json_bytes(state.to_dict()))


def _make_output_read_only(value: object) -> None:
    path, parent_descriptor = _anchored_parent(value)
    descriptor = -1
    try:
        before = os.stat(path.name, dir_fd=parent_descriptor, follow_symlinks=False)
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
            raise OSError
        descriptor = os.open(
            path.name,
            os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC,
            dir_fd=parent_descriptor,
        )
        opened = os.fstat(descriptor)
        if _metadata_signature(before) != _metadata_signature(opened):
            raise OSError
        os.fchmod(descriptor, 0o444)
        after = os.fstat(descriptor)
        current = os.stat(path.name, dir_fd=parent_descriptor, follow_symlinks=False)
        identity = lambda metadata: (metadata.st_dev, metadata.st_ino, metadata.st_nlink)
        if (
            identity(opened) != identity(after)
            or _metadata_signature(after) != _metadata_signature(current)
            or stat.S_IMODE(after.st_mode) != 0o444
            or not _directory_is_bound(parent_descriptor, path.parent)
        ):
            raise OSError
    except OSError:
        raise OperationFailure("read-only output installation failed") from None
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        os.close(parent_descriptor)


def _preflight_outputs(*values: object) -> None:
    identities: set[tuple[int, int, str]] = set()
    for value in values:
        _, identity = _preflight_output_identity(value)
        if identity in identities:
            raise InvalidInput("output paths were not distinct")
        identities.add(identity)


def _validate_replay_output(value: object, expected: bytes | None) -> None:
    path, parent_descriptor = _anchored_parent(value)
    try:
        metadata = _output_metadata(parent_descriptor, path.name)
        if expected is None:
            if metadata is not None:
                raise InvalidInput("replay output did not match")
        elif metadata is None:
            raise InvalidInput("replay output did not match")
        else:
            try:
                existing = _read_from_parent(
                    parent_descriptor,
                    path.name,
                    maximum=_MAX_FILE_BYTES,
                )
            except OSError:
                raise InvalidInput("replay output did not match") from None
            if existing != expected:
                raise InvalidInput("replay output did not match")
        if not _directory_is_bound(parent_descriptor, path.parent):
            raise InvalidInput("replay output did not match")
    finally:
        os.close(parent_descriptor)


def _assumptions_result_binding_path(confirmation_output: object) -> str:
    confirmation_path = _path_value(confirmation_output)
    if confirmation_path.name == _ASSUMPTIONS_RESULT_BINDING_NAME:
        raise InvalidInput("confirmation output path was invalid")
    return str(confirmation_path.with_name(_ASSUMPTIONS_RESULT_BINDING_NAME))


def _assumptions_result_binding(
    *,
    preparation_sha256: str,
    result_body: bytes,
    confirmation_body: bytes,
    evidence_body: bytes,
    assumptions_body: bytes,
    handoff_body: bytes,
    public_reply_body: bytes | None,
) -> bytes:
    def digest(body: bytes) -> str:
        return hashlib.sha256(body).hexdigest()

    return _json_bytes(
        {
            "schema": 1,
            "preparation_sha256": preparation_sha256,
            "result_sha256": digest(result_body),
            "output_sha256": {
                "confirmation": digest(confirmation_body),
                "evidence": digest(evidence_body),
                "assumptions": digest(assumptions_body),
                "handoff": digest(handoff_body),
                "public_reply": (
                    None if public_reply_body is None else digest(public_reply_body)
                ),
            },
        }
    )


def _read_state(path_value: object, *, optional: bool = False) -> TaskState | None:
    path = _explicit_path(path_value, may_not_exist=optional)
    if optional and not path.exists():
        return None
    value = _read_json(str(path))
    try:
        return TaskState.from_dict(value)
    except (TypeError, ValueError):
        raise InvalidInput("State was invalid") from None


def _dispatch(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise InvalidInput("dispatch was invalid")
    if set(value) == _LEGACY_DISPATCH_KEYS:
        item = dict(value)
        item["trigger_kind"] = "comment"
    elif set(value) == _DISPATCH_KEYS:
        item = dict(value)
    else:
        raise InvalidInput("dispatch had invalid fields")
    if item["source_repository"] != _SOURCE_REPOSITORY:
        raise InvalidInput("dispatch repository was invalid")
    number = _positive_int(item["discussion_number"], "discussion number")
    discussion_id = _string(item["discussion_node_id"], "Discussion node ID")
    trigger_id = _string(item["triggering_comment_node_id"], "triggering comment ID")
    if _NODE_ID.fullmatch(discussion_id) is None or _NODE_ID.fullmatch(trigger_id) is None:
        raise InvalidInput("dispatch node ID was invalid")
    trigger_kind = item["trigger_kind"]
    if type(trigger_kind) is not str or trigger_kind not in {
        "comment",
        "proposal_pass",
    }:
        raise InvalidInput("dispatch trigger kind was invalid")
    return {
        "source_repository": _SOURCE_REPOSITORY,
        "discussion_number": number,
        "discussion_node_id": discussion_id,
        "triggering_comment_node_id": trigger_id,
        "trigger_kind": trigger_kind,
    }


def _validate_discussion(value: object, dispatch: Mapping[str, object]) -> Discussion:
    if type(value) is not Discussion:
        raise InvalidInput("Discussion response was invalid")
    for field in (
        value.repository_id,
        value.repository,
        value.repository_name,
        value.node_id,
        value.category_id,
        value.category_name,
        value.title,
        value.body,
        value.url,
        value.author_login,
    ):
        _string(field, "Discussion field", allow_empty=field in {value.title, value.body})
    _positive_int(value.number, "Discussion number")
    _positive_int(value.author_id, "Discussion author ID")
    if (
        value.repository != _SOURCE_REPOSITORY
        or value.repository_name != SOURCE.name
        or value.number != dispatch["discussion_number"]
        or value.node_id != dispatch["discussion_node_id"]
        or value.category_name != _SOURCE_CATEGORY
        or value.url
        != f"https://github.com/{_SOURCE_REPOSITORY}/discussions/{value.number}"
    ):
        raise AuthorizationFailure("Discussion authorization failed")
    from .pipeline import select
    try:
        route = select(value.body)
    except ValueError:
        raise InvalidInput("Discussion intake metadata was invalid") from None
    expected_route = "science" if SOURCE.name == "OpenRSI-X" else "general"
    if route != expected_route:
        raise AuthorizationFailure("Discussion pipeline did not match its source repository")
    return value


def _validate_comments(
    value: object,
    *,
    discussion: Discussion,
    trigger_id: str,
    authorized_actors: frozenset[tuple[str, int]],
    trigger_kind: str | None = None,
    approval: Approval | None = None,
    viewer_login: str | None = None,
) -> tuple[DiscussionComment, ...]:
    if not isinstance(value, (tuple, list)) or len(value) > 100_000:
        raise InvalidInput("comment history was invalid")
    result: list[DiscussionComment] = []
    seen: set[str] = set()
    for comment in value:
        if type(comment) is not DiscussionComment:
            raise InvalidInput("comment history was invalid")
        for field in (
            comment.node_id,
            comment.body,
            comment.author_login,
            comment.created_at,
            comment.updated_at,
        ):
            _string(field, "comment field", allow_empty=field == comment.body)
        _positive_int(comment.author_id, "comment author ID")
        if (
            _NODE_ID.fullmatch(comment.node_id) is None
            or comment.node_id in seen
            or type(comment.viewer_can_delete) is not bool
            or (
                comment.reply_to_node_id is not None
                and (
                    type(comment.reply_to_node_id) is not str
                    or _NODE_ID.fullmatch(comment.reply_to_node_id) is None
                )
            )
        ):
            raise InvalidInput("comment history contained a duplicate or invalid ID")
        seen.add(comment.node_id)
        result.append(comment)
    if any(
        comment.reply_to_node_id is not None
        and comment.reply_to_node_id not in seen
        for comment in result
    ):
        raise InvalidInput("comment history contained an unknown reply parent")
    trigger = next((item for item in result if item.node_id == trigger_id), None)
    if trigger is None:
        raise AuthorizationFailure("trigger authorization failed")
    if trigger_kind is not None:
        if (
            viewer_login is None
            or trigger_authority_kind(
                trigger,
                approval,
                viewer_login,
                discussion.node_id,
                authorized_actors,
            )
            != trigger_kind
        ):
            raise AuthorizationFailure("trigger authorization failed")
    return tuple(result)


def _comment_dict(comment: DiscussionComment) -> dict[str, object]:
    return {
        "node_id": comment.node_id,
        "body": comment.body,
        "author_login": comment.author_login,
        "author_id": comment.author_id,
        "created_at": comment.created_at,
        "updated_at": comment.updated_at,
    }


def _comments_artifact(comments: Sequence[DiscussionComment]) -> dict[str, object]:
    return {"schema": 1, "comments": [_comment_dict(item) for item in comments]}


def _comments_artifact_value(value: object) -> tuple[DiscussionComment, ...]:
    item = _exact(value, _COMMENTS_KEYS, "comments artifact")
    if type(item["schema"]) is not int or item["schema"] != 1:
        raise InvalidInput("comments artifact schema was invalid")
    values = item["comments"]
    if type(values) is not list or len(values) > 100_000:
        raise InvalidInput("comments artifact was invalid")
    result: list[DiscussionComment] = []
    seen: set[str] = set()
    for raw_comment in values:
        comment = _exact(raw_comment, _COMMENT_KEYS, "comment")
        model = DiscussionComment(
            _string(comment["node_id"], "comment ID"),
            _string(comment["body"], "comment body", allow_empty=True),
            _string(comment["author_login"], "comment author"),
            _positive_int(comment["author_id"], "comment author ID"),
            _string(comment["created_at"], "comment creation"),
            _string(comment["updated_at"], "comment update"),
        )
        if model.node_id in seen:
            raise InvalidInput("duplicate comment ID")
        seen.add(model.node_id)
        result.append(model)
    result.sort(key=lambda value: (value.created_at, value.node_id))
    return tuple(result)


def _read_comments_artifact(path: object) -> tuple[DiscussionComment, ...]:
    return _comments_artifact_value(_read_json(path))


def _authorized_actors_value(value: object) -> frozenset[tuple[str, int]]:
    if type(value) is not list or not value or len(value) > 10_000:
        raise InvalidInput("authorized actors were invalid")
    actors: set[tuple[str, int]] = set()
    logins: set[str] = set()
    identifiers: set[int] = set()
    for raw_actor in value:
        actor = _exact(raw_actor, _ACTOR_KEYS, "authorized actor")
        login = _string(actor["login"], "authorized actor login")
        identifier = _positive_int(actor["id"], "authorized actor ID")
        normalized = login.casefold()
        if (
            _GITHUB_LOGIN.fullmatch(login) is None
            or normalized in logins
            or identifier in identifiers
        ):
            raise InvalidInput("authorized actors were invalid")
        logins.add(normalized)
        identifiers.add(identifier)
        actors.add((login, identifier))
    return frozenset(actors)


def _authorized_actors_json(
    actors: frozenset[tuple[str, int]],
) -> list[dict[str, object]]:
    return [
        {"login": login, "id": identifier}
        for login, identifier in sorted(
            actors, key=lambda actor: (actor[0].casefold(), actor[1])
        )
    ]


def _current_authorized_actors(
    discussion: Discussion,
    organization_owners: frozenset[tuple[str, int]],
) -> frozenset[tuple[str, int]]:
    values = _authorized_actors_json(
        organization_owners | {(discussion.author_login, discussion.author_id)}
    )
    return _authorized_actors_value(values)


def _token(runtime: Runtime, name: str) -> str:
    try:
        value = runtime.environment().get(name)
    except Exception:  # noqa: BLE001 - custom environment mappings are untrusted.
        raise OperationFailure("environment could not be read") from None
    if type(value) is not str or not value or any(character in value for character in "\r\n\x00"):
        raise OperationFailure("required credential was unavailable")
    return value


def _discussion_client(runtime: Runtime) -> tuple[GitHubClient, str]:
    token = _token(runtime, _DISCUSSION_APP_TOKEN_ENV)
    try:
        bot_login = runtime.environment().get(_DISCUSSION_BOT_LOGIN_ENV)
    except Exception:  # noqa: BLE001 - custom environment mappings are untrusted.
        raise OperationFailure("environment could not be read") from None
    bot_login = _string(bot_login, "Discussion App bot login")
    client = runtime.github_client(token, viewer_login=bot_login)
    try:
        viewer = _string(client.viewer_login, "viewer login")
    except Exception:  # noqa: BLE001 - external client identity is untrusted.
        raise OperationFailure("GitHub viewer identity was unavailable") from None
    if viewer != bot_login:
        raise AuthorizationFailure("Discussion App identity did not match")
    return client, viewer


def _initial_state(
    discussion: Discussion,
    approval: Approval,
    skills_commit: str,
    public_commit: str,
) -> TaskState:
    return TaskState(
        schema=1,
        source=Source(
            repository=_SOURCE_REPOSITORY,
            discussion_number=discussion.number,
            discussion_node_id=discussion.node_id,
            discussion_url=discussion.url,
            author_login=discussion.author_login,
            author_id=discussion.author_id,
        ),
        proposal=approval,
        skills=Skills(_SKILLS_REPOSITORY, skills_commit),
        public=PublicRevision("OpenRSI-Foundation/OpenRSI-Index", public_commit),
        phase=Phase.ASSUMPTIONS,
        result=None,
        processed_comment_ids=(),
        confirmation=Confirmation(0, None, None),
        publication=Publication(None, None, None, None),
    )


def _approval(value: object, discussion: Discussion) -> Approval:
    if type(value) is not Approval:
        raise InvalidInput("approval response was invalid")
    if (
        _SHA256.fullmatch(value.sha256) is None
        or value.decision not in {"Pass", "Accept", "Strong Accept"}
        or not value.review_comment_id
    ):
        raise InvalidInput("approval response was invalid")
    if value.sha256 != canonical_proposal_hash(discussion.title, discussion.body):
        raise AuthorizationFailure("approval was stale")
    return value


def _approval_marker(
    comments: Sequence[DiscussionComment],
    viewer: str,
    discussion_node_id: str,
    approval: Approval,
) -> DiscussionComment:
    reviews = []
    for comment in comments:
        if comment.author_login != viewer:
            continue
        marker = parse_review_marker(comment.body, discussion_node_id)
        if marker is not None:
            reviews.append(
                (comment.updated_at, comment.created_at, comment.node_id, comment, marker)
            )
    if not reviews:
        raise InvalidInput("current approval marker was unavailable")
    _, _, _, comment, marker = max(reviews)
    if (
        comment.node_id != approval.review_comment_id
        or marker.proposal_sha256 != approval.sha256
        or marker.decision != approval.decision
    ):
        raise InvalidInput("current approval marker did not match")
    return comment


def _stale_recovery_candidate(
    state: TaskState,
    approval: Approval,
    comments: Sequence[DiscussionComment],
    marker: DiscussionComment,
    authorized_actors: frozenset[tuple[str, int]],
) -> TaskState:
    if state.phase is Phase.PUBLISHED:
        # An edited Discussion cannot replace an already published contract.
        # Retain that contract and reconcile this trigger as a status request.
        return state
    if (
        approval.sha256 != state.proposal.sha256
        and (
            state.phase is Phase.PUBLISHED
            or state.publication.repository_id is not None
        )
    ):
        raise InvalidInput("reserved or published State proposal was immutable")
    candidate = state.with_proposal(approval)
    if state.phase is not Phase.STALE_PROPOSAL:
        return candidate
    if approval.sha256 == state.proposal.sha256:
        recovered = replace(candidate, phase=Phase.ASSUMPTIONS)
        recovered.to_dict()
        return recovered
    rejected_before_review = [
        comment.node_id
        for comment in comments
        if (comment.author_login, comment.author_id) in authorized_actors
        and comment.updated_at == comment.created_at
        and comment.created_at <= marker.updated_at
        and parse_task_command(comment.body) is not None
    ]
    recovered = replace(
        candidate,
        processed_comment_ids=_processed(candidate, rejected_before_review),
    )
    recovered.to_dict()
    return recovered


def _observed_approval(
    state: TaskState,
    comments: Sequence[DiscussionComment],
    viewer: str,
) -> Approval:
    """Published status can refer to a newer review without changing State."""
    if state.phase is Phase.PUBLISHED:
        reviews = [
            (comment, parse_review_marker(comment.body, state.source.discussion_node_id))
            for comment in comments if comment.author_login == viewer
        ]
        reviews = [(comment, marker) for comment, marker in reviews if marker is not None]
        if reviews:
            comment, marker = max(reviews, key=lambda item: (
                item[0].updated_at, item[0].created_at, item[0].node_id,
            ))
            if marker.decision in {"Pass", "Accept"}:
                return Approval(marker.proposal_sha256, marker.decision, comment.node_id)
    return state.proposal


def _state_at_current_skills_revision(
    state: TaskState,
    skills_commit: str,
) -> TaskState:
    expected = Skills(_SKILLS_REPOSITORY, skills_commit)
    if state.skills == expected:
        return state
    if (
        state.phase not in {Phase.PUBLISHING, Phase.PUBLISHED}
        and state.publication == Publication(None, None, None, None)
    ):
        migrated = replace(state, skills=expected)
        migrated.to_dict()
        return migrated
    raise InvalidInput("State skills revision did not match")


def _state_source_matches(state: TaskState, discussion: Discussion) -> bool:
    source = state.source
    return (
        source.repository == discussion.repository
        and source.discussion_number == discussion.number
        and source.discussion_node_id == discussion.node_id
        and source.discussion_url == discussion.url
        and source.author_login == discussion.author_login
        and source.author_id == discussion.author_id
    )


def _confirm_id(
    state: TaskState,
    comments: Sequence[DiscussionComment],
    plan_ids: Sequence[str],
    rejected_ids: Sequence[str],
    authorized_actors: frozenset[tuple[str, int]],
) -> str | None:
    allowed = set(plan_ids) - set(rejected_ids)

    def eligible(
        kind: CommandKind,
        *,
        identifiers: set[str] | None = None,
    ) -> list[DiscussionComment]:
        return [
            comment
            for comment in comments
            if (identifiers is None or comment.node_id in identifiers)
            and comment.updated_at == comment.created_at
            and (comment.author_login, comment.author_id) in authorized_actors
            and (parsed := parse_task_command(comment.body)) is not None
            and parsed.kind is kind
        ]

    if state.phase is Phase.CONFIRMED:
        feedback = eligible(CommandKind.FEEDBACK, identifiers=allowed)
        if feedback:
            return max(feedback, key=lambda item: (item.created_at, item.node_id)).node_id
        bound_id = state.confirmation.confirmed_by_comment_id
        bound = [
            comment
            for kind in (CommandKind.START, CommandKind.FEEDBACK, CommandKind.CONFIRM)
            for comment in eligible(kind)
            if comment.node_id == bound_id
        ]
        if len(bound) != 1:
            raise InvalidInput("generation authority was invalid")
        return bound[0].node_id

    feedback = eligible(CommandKind.FEEDBACK, identifiers=allowed)
    if feedback or state.confirmation.sha256 is None:
        candidates = [
            *eligible(CommandKind.START, identifiers=allowed),
            *feedback,
        ]
    else:
        candidates = [
            comment
            for kind in (CommandKind.START, CommandKind.CONFIRM)
            for comment in eligible(kind, identifiers=allowed)
        ]
    if len(candidates) != 1:
        if (feedback or state.confirmation.sha256 is None) and candidates:
            return max(candidates, key=lambda item: (item.created_at, item.node_id)).node_id
        raise InvalidInput("generation requires exactly one eligible authority command")
    return candidates[0].node_id


def _prepare(args: argparse.Namespace, runtime: Runtime) -> dict[str, object]:
    dispatch = _dispatch(_read_json(args.dispatch))
    skills_commit = _string(args.skills_commit, "skills commit")
    if _COMMIT.fullmatch(skills_commit) is None:
        raise InvalidInput("skills commit was invalid")
    public_commit = _string(args.public_commit, "Public commit")
    if _COMMIT.fullmatch(public_commit) is None:
        raise InvalidInput("Public commit was invalid")
    client, viewer = _discussion_client(runtime)
    try:
        discussion = _validate_discussion(
            client.fetch_discussion(
                dispatch["discussion_number"],
                expected_node_id=dispatch["discussion_node_id"],
            ),
            dispatch,
        )
        fetched_comments = client.fetch_all_comments(
            discussion,
            triggering_node_id=dispatch["triggering_comment_node_id"],
        )
        authorized_actors = _current_authorized_actors(
            discussion,
            client.fetch_organization_owners("OpenRSI-Foundation"),
        )
        comments = _validate_comments(
            fetched_comments,
            discussion=discussion,
            trigger_id=dispatch["triggering_comment_node_id"],
            authorized_actors=authorized_actors,
        )
        reported_approval = client.find_current_approval(discussion, comments)
    except (InvalidInput, AuthorizationFailure):
        raise
    except Exception:  # noqa: BLE001 - injected/network boundary failures are untrusted.
        raise OperationFailure("authoritative Discussion fetch failed") from None
    derived_approval = select_current_approval(
        comments,
        viewer,
        discussion.title,
        discussion.body,
        discussion.node_id,
    )
    if reported_approval is None or reported_approval != derived_approval:
        raise AuthorizationFailure("current accepted approval was unavailable")
    approved = _approval(derived_approval, discussion)
    try:
        marker = _approval_marker(comments, viewer, discussion.node_id, approved)
    except InvalidInput:
        raise AuthorizationFailure("current accepted approval marker was invalid") from None
    trigger = next(
        comment
        for comment in comments
        if comment.node_id == dispatch["triggering_comment_node_id"]
    )
    if trigger_authority_kind(
        trigger,
        approved,
        viewer,
        discussion.node_id,
        authorized_actors,
    ) != dispatch["trigger_kind"]:
        raise AuthorizationFailure("trigger authorization failed")
    comments = tuple(sorted(comments, key=lambda item: (item.created_at, item.node_id)))

    state_before = _read_state(args.state, optional=True)
    if state_before is None:
        candidate = _initial_state(discussion, approved, skills_commit, public_commit)
    else:
        if not _state_source_matches(state_before, discussion):
            raise AuthorizationFailure("State source did not match Discussion")
        transition_state = (
            state_before
            if state_before.phase in {Phase.PUBLISHING, Phase.PUBLISHED}
            else _state_at_current_skills_revision(state_before, skills_commit)
        )
        if state_before.public != PublicRevision("OpenRSI-Foundation/OpenRSI-Index", public_commit):
            raise InvalidInput("State Public revision did not match")
        candidate = _stale_recovery_candidate(
            transition_state,
            approved,
            comments,
            marker,
            authorized_actors,
        )
    automatic = dispatch["trigger_kind"] == "proposal_pass"
    plan = (
        reconcile_automatic_pass(
            state_before,
            candidate,
            marker,
            comments=comments,
            authorized_actors=authorized_actors,
        )
        if automatic
        else reconcile_commands(
            candidate if state_before is not None else None,
            comments,
            candidate.source,
            authorized_actors=authorized_actors,
            viewer_login=viewer,
        )
    )
    confirm_id = (
        (
            marker.node_id
            if automatic
            else _confirm_id(
                candidate,
                comments,
                plan.processed_comment_ids,
                plan.rejected_command_ids,
                authorized_actors,
            )
        )
        if plan.mode in {RunMode.ASSUME, RunMode.REVISE, RunMode.GENERATE}
        else None
    )
    proposal_bytes = discussion.body.encode("utf-8")
    feedback_bytes = _json_bytes(list(plan.feedback))
    comments_bytes = _json_bytes(_comments_artifact(comments))
    preparation = {
        "schema": 1,
        "dispatch": dispatch,
        "state_before": None if state_before is None else state_before.to_dict(),
        "state_before_sha256": _canonical_hash(
            None if state_before is None else state_before.to_dict()
        ),
        "candidate_state": candidate.to_dict(),
        "plan": {
            "mode": plan.mode.value,
            "feedback": list(plan.feedback),
            "processed_comment_ids": list(plan.processed_comment_ids),
            "rejected_command_ids": list(plan.rejected_command_ids),
        },
        "confirm_comment_id": confirm_id,
        "comments": _comments_artifact(comments),
        "viewer_login": viewer,
        "authorized_actors": _authorized_actors_json(authorized_actors),
        "public_input_sha256": {
            "proposal": hashlib.sha256(proposal_bytes).hexdigest(),
            "feedback": hashlib.sha256(feedback_bytes).hexdigest(),
            "comments": hashlib.sha256(comments_bytes).hexdigest(),
        },
    }
    preparation_bytes = _json_bytes(preparation)
    preparation_sha256 = hashlib.sha256(preparation_bytes).hexdigest()
    duplicate = (
        state_before is not None
        and dispatch["triggering_comment_node_id"] in state_before.processed_comment_ids
        and plan.mode is RunMode.NOOP
        and not plan.processed_comment_ids
    )
    _preflight_outputs(
        args.preparation_out,
        args.proposal_out,
        args.feedback_out,
        args.comments_out,
    )
    if args.materialize_local_inputs and not args.dry_run:
        raise InvalidInput("local dry-run materialization requires --dry-run")
    durable_prepare_state: TaskState | None = None
    if (
        state_before is not None
        and plan.processed_comment_ids
        and (
            (
                state_before.phase is Phase.STALE_PROPOSAL
                and approved.sha256 == state_before.proposal.sha256
                and plan.mode in {RunMode.NOOP, RunMode.STATUS}
            )
            or plan.mode is RunMode.STATUS
        )
    ):
        durable_prepare_state = replace(
            candidate,
            processed_comment_ids=_processed(
                candidate,
                plan.processed_comment_ids,
            ),
        )
        durable_prepare_state.to_dict()
        _preflight_output(args.state)
    changed = False
    state_changed = False
    materialize_inputs = not args.dry_run or args.materialize_local_inputs
    if materialize_inputs and (not duplicate or args.materialize_observations):
        changed |= _atomic_write(args.preparation_out, preparation_bytes)
        changed |= _atomic_write(args.proposal_out, proposal_bytes)
        changed |= _atomic_write(args.feedback_out, feedback_bytes)
        changed |= _atomic_write(args.comments_out, comments_bytes)
        for agent_input in (
            args.preparation_out,
            args.proposal_out,
            args.feedback_out,
        ):
            _make_output_read_only(agent_input)
        if not args.dry_run and durable_prepare_state is not None:
            state_changed = _write_state(args.state, durable_prepare_state)
            changed |= state_changed
    return {
        "ok": True,
        "command": "prepare",
        "mode": plan.mode.value,
        "changed": changed,
        "state_changed": state_changed,
        "dry_run": bool(args.dry_run),
        "preparation_sha256": preparation_sha256,
    }


def _read_preparation(path: object, expected_sha256: object) -> dict[str, Any]:
    expected = _string(expected_sha256, "preparation digest")
    if _SHA256.fullmatch(expected) is None:
        raise InvalidInput("preparation digest was invalid")
    _, body = _read_bytes(path)
    if hashlib.sha256(body).hexdigest() != expected:
        raise InvalidInput("preparation digest did not match")
    item = _exact(_decode_json(body), _PREPARATION_KEYS, "preparation")
    if type(item["schema"]) is not int or item["schema"] != 1:
        raise InvalidInput("preparation schema was invalid")
    item["dispatch"] = _dispatch(item["dispatch"])
    before = item["state_before"]
    before_state: TaskState | None = None
    if before is not None:
        try:
            before_state = TaskState.from_dict(before)
            before = before_state.to_dict()
        except (TypeError, ValueError):
            raise InvalidInput("preparation State was invalid") from None
    digest = _string(item["state_before_sha256"], "State binding")
    if _SHA256.fullmatch(digest) is None or digest != _canonical_hash(before):
        raise InvalidInput("preparation State binding was invalid")
    try:
        candidate = TaskState.from_dict(item["candidate_state"])
    except (TypeError, ValueError):
        raise InvalidInput("candidate State was invalid") from None
    plan = _exact(item["plan"], _PLAN_KEYS, "preparation plan")
    try:
        mode = RunMode(plan["mode"])
    except (TypeError, ValueError):
        raise InvalidInput("preparation mode was invalid") from None
    # Distinct comments may legitimately contain the same feedback or retry.
    feedback = _string_list(plan["feedback"], "feedback", unique=False)
    processed = _string_list(plan["processed_comment_ids"], "processed comment ID")
    rejected = _string_list(plan["rejected_command_ids"], "rejected command ID")
    if not set(rejected).issubset(processed):
        raise InvalidInput("rejected commands were not processed")
    confirm = item["confirm_comment_id"]
    if confirm is not None:
        confirm = _string(confirm, "confirmation comment ID")
    if (mode in {RunMode.ASSUME, RunMode.REVISE, RunMode.GENERATE}) is not (
        confirm is not None
    ):
        raise InvalidInput("confirmation binding was invalid")
    comments = _comments_artifact_value(item["comments"])
    viewer = _string(item["viewer_login"], "viewer login")
    authorized_actors = _authorized_actors_value(item["authorized_actors"])
    public_input_sha256 = _exact(
        item["public_input_sha256"],
        _PUBLIC_INPUT_SHA256_KEYS,
        "preparation public input binding",
    )
    for name, value in public_input_sha256.items():
        if type(value) is not str or _SHA256.fullmatch(value) is None:
            raise InvalidInput(f"{name} public input binding was invalid")
    dispatch = item["dispatch"]
    if (
        candidate.source.repository != dispatch["source_repository"]
        or candidate.source.discussion_number != dispatch["discussion_number"]
        or candidate.source.discussion_node_id != dispatch["discussion_node_id"]
    ):
        raise InvalidInput("candidate source did not match dispatch")
    trigger = next(
        (
            comment
            for comment in comments
            if comment.node_id == dispatch["triggering_comment_node_id"]
        ),
        None,
    )
    observed_approval = _observed_approval(candidate, comments, viewer)
    if (
        trigger is None
        or trigger_authority_kind(
            trigger,
            observed_approval,
            viewer,
            candidate.source.discussion_node_id,
            authorized_actors,
        )
        != dispatch["trigger_kind"]
        or (candidate.source.author_login, candidate.source.author_id)
        not in authorized_actors
    ):
        raise InvalidInput("preparation history did not match source")
    try:
        marker = _approval_marker(
            comments,
            viewer,
            candidate.source.discussion_node_id,
            observed_approval,
        )
    except InvalidInput:
        raise InvalidInput("candidate approval marker was invalid") from None
    if before_state is None:
        if (
            candidate.phase is not Phase.ASSUMPTIONS
            or candidate.result is not None
            or candidate.processed_comment_ids
            or candidate.confirmation != Confirmation(0, None, None)
            or candidate.publication != Publication(None, None, None, None)
        ):
            raise InvalidInput("initial candidate transition was invalid")
    else:
        transition_before = _state_at_current_skills_revision(
            before_state,
            candidate.skills.commit,
        )
        expected_candidate = _stale_recovery_candidate(
            transition_before,
            observed_approval,
            comments,
            marker,
            authorized_actors,
        )
        if candidate != expected_candidate:
            raise InvalidInput("candidate transition was invalid")
    automatic = dispatch["trigger_kind"] == "proposal_pass"
    derived = (
        reconcile_automatic_pass(
            before_state,
            candidate,
            marker,
            comments=comments,
            authorized_actors=authorized_actors,
        )
        if automatic
        else reconcile_commands(
            candidate if before_state is not None else None,
            comments,
            candidate.source,
            authorized_actors=authorized_actors,
            viewer_login=viewer,
        )
    )
    derived_confirm = (
        (
            marker.node_id
            if automatic
            else _confirm_id(
                candidate,
                comments,
                derived.processed_comment_ids,
                derived.rejected_command_ids,
                authorized_actors,
            )
        )
        if derived.mode in {RunMode.ASSUME, RunMode.REVISE, RunMode.GENERATE}
        else None
    )
    if (
        mode is not derived.mode
        or feedback != list(derived.feedback)
        or processed != list(derived.processed_comment_ids)
        or rejected != list(derived.rejected_command_ids)
        or confirm != derived_confirm
    ):
        raise InvalidInput("preparation plan was invalid")
    return {
        "schema": 1,
        "dispatch": item["dispatch"],
        "state_before": before,
        "state_before_sha256": digest,
        "candidate_state": candidate,
        "plan": {
            "mode": mode,
            "feedback": feedback,
            "processed_comment_ids": processed,
            "rejected_command_ids": rejected,
        },
        "confirm_comment_id": confirm,
        "comments": comments,
        "viewer_login": viewer,
        "authorized_actors": authorized_actors,
        "public_input_sha256": dict(public_input_sha256),
        "raw_body": body,
    }


def _processed(state: TaskState, identifiers: Sequence[str]) -> tuple[str, ...]:
    result = list(state.processed_comment_ids)
    for identifier in identifiers:
        if identifier not in result:
            result.append(identifier)
    return tuple(result)


def _current_matches_before(current: TaskState | None, preparation: Mapping[str, Any]) -> bool:
    value = None if current is None else current.to_dict()
    return (
        value == preparation["state_before"]
        and _canonical_hash(value) == preparation["state_before_sha256"]
    )


def _output_root_is_empty(path_value: object) -> None:
    root, parent_descriptor = _anchored_parent(path_value)
    descriptor = -1
    try:
        before = os.stat(
            root.name,
            dir_fd=parent_descriptor,
            follow_symlinks=False,
        )
        if not stat.S_ISDIR(before.st_mode):
            raise OSError
        descriptor = os.open(
            root.name,
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
            dir_fd=parent_descriptor,
        )
        opened = os.fstat(descriptor)
        if _metadata_signature(before) != _metadata_signature(opened):
            raise OSError
        with os.scandir(descriptor) as entries:
            if any(entries):
                raise InvalidInput("task output must be absent before confirmation")
        after = os.fstat(descriptor)
        current = os.stat(
            root.name,
            dir_fd=parent_descriptor,
            follow_symlinks=False,
        )
        if (
            _metadata_signature(opened) != _metadata_signature(after)
            or _metadata_signature(after) != _metadata_signature(current)
            or not _directory_is_bound(parent_descriptor, root.parent)
        ):
            raise InvalidInput("task output must be absent before confirmation")
    except InvalidInput:
        raise
    except OSError:
        raise InvalidInput("task output could not be inspected") from None
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        os.close(parent_descriptor)


def _apply_assumptions(args: argparse.Namespace, runtime: Runtime) -> dict[str, object]:
    del runtime
    preparation = _read_preparation(
        args.preparation, args.expected_preparation_sha256
    )
    mode = preparation["plan"]["mode"]
    if mode not in {RunMode.ASSUME, RunMode.REVISE}:
        raise InvalidInput("preparation is not an assumption run")
    _output_root_is_empty(args.output_root)
    _, result_body = _read_bytes(args.result)
    raw = _decode_json(result_body)
    try:
        result = parse_assumptions_result(raw)
    except AgentInvocationFailure:
        raise OperationFailure("assumption invocation failed; see Agent evidence and handoff") from None
    except AgentResultError:
        raise InvalidInput("assumptions result was invalid") from None
    for name in ("proposal", "feedback", "comments"):
        _, public_body = _read_bytes(getattr(args, name))
        if hashlib.sha256(public_body).hexdigest() != preparation[
            "public_input_sha256"
        ][name]:
            raise InvalidInput("assumption public input binding did not match")
    confirmation_body = result.confirmation_markdown.encode("utf-8")
    evidence_body = result.evidence_markdown.encode("utf-8")
    assumptions_body = result.assumptions_markdown.encode("utf-8")
    handoff_body = result.handoff_markdown.encode("utf-8")
    candidate: TaskState = preparation["candidate_state"]
    processed = _processed(candidate, preparation["plan"]["processed_comment_ids"])
    confirm_id = preparation["confirm_comment_id"]
    assert isinstance(confirm_id, str)
    reply_artifact_bytes: bytes | None = None
    if result.status is AssumptionsStatus.READY:
        base = replace(candidate, phase=Phase.ASSUMPTIONS, result=None)
        next_state = replace(
            base.with_confirmation(confirmation_body, confirm_id),
            processed_comment_ids=processed,
            publication=Publication(None, None, None, None),
        )
    else:
        if result.blocker_kind is not BlockerKind.CONTRIBUTOR_INPUT:
            raise InvalidInput("assumptions blocker was not contributor-owned")
        reply_kind = "blocked"
        public_reply_text = validate_contributor_text(result.public_blocker)
        next_state = replace(
            candidate,
            phase=Phase.ASSUMPTIONS,
            result=FinalStatus.BLOCKED,
            processed_comment_ids=processed,
            confirmation=Confirmation(candidate.confirmation.version, None, None),
            publication=Publication(None, None, None, None),
        )
        next_state.to_dict()
        confirmation_body = b""
        reply_artifact_bytes = _json_bytes(
            {
                "schema": 1,
                "kind": reply_kind,
                "discussion_node_id": next_state.source.discussion_node_id,
                "confirmation_version": next_state.confirmation.version,
                "source_result_sha256": hashlib.sha256(result_body).hexdigest(),
                "text": public_reply_text,
            }
        )
    binding_path = _assumptions_result_binding_path(args.confirmation_out)
    binding_body = _assumptions_result_binding(
        preparation_sha256=args.expected_preparation_sha256,
        result_body=result_body,
        confirmation_body=confirmation_body,
        evidence_body=evidence_body,
        assumptions_body=assumptions_body,
        handoff_body=handoff_body,
        public_reply_body=reply_artifact_bytes,
    )
    current = _read_state(args.state, optional=True)
    replayed = current == next_state
    if not replayed and not _current_matches_before(current, preparation):
        raise InvalidInput("preparation was stale")
    _preflight_outputs(
        args.confirmation_out,
        args.evidence_out,
        args.assumptions_out,
        args.handoff_out,
        args.public_reply_out,
        binding_path,
        args.state,
    )
    if replayed:
        _validate_replay_output(binding_path, binding_body)
        _validate_replay_output(args.confirmation_out, confirmation_body)
        _validate_replay_output(args.evidence_out, evidence_body)
        _validate_replay_output(args.assumptions_out, assumptions_body)
        _validate_replay_output(args.handoff_out, handoff_body)
        _validate_replay_output(args.public_reply_out, reply_artifact_bytes)
    changed = False
    if not args.dry_run:
        changed |= _atomic_write(args.confirmation_out, confirmation_body)
        changed |= _atomic_write(args.evidence_out, evidence_body)
        changed |= _atomic_write(args.assumptions_out, assumptions_body)
        changed |= _atomic_write(args.handoff_out, handoff_body)
        if reply_artifact_bytes is not None:
            changed |= _atomic_write(args.public_reply_out, reply_artifact_bytes)
        else:
            changed |= _atomic_remove(args.public_reply_out)
        changed |= _atomic_write(binding_path, binding_body)
        changed |= _write_state(args.state, next_state)
    output = {
        "ok": True,
        "command": "apply-assumptions",
        "status": result.status.value,
        "phase": next_state.phase.value,
        "confirmation_version": next_state.confirmation.version,
        "changed": changed,
        "replayed": replayed,
        "dry_run": bool(args.dry_run),
        "auto_bound": result.status is AssumptionsStatus.READY,
    }
    if reply_artifact_bytes is not None:
        output["reply_kind"] = reply_kind
        output["reply_artifact_sha256"] = hashlib.sha256(
            reply_artifact_bytes
        ).hexdigest()
    return output


def _bind_confirmation(args: argparse.Namespace, runtime: Runtime) -> dict[str, object]:
    del runtime
    preparation = _read_preparation(
        args.preparation, args.expected_preparation_sha256
    )
    if preparation["plan"]["mode"] is not RunMode.GENERATE:
        raise InvalidInput("preparation is not a confirmation run")
    candidate: TaskState = preparation["candidate_state"]
    confirm_id = preparation["confirm_comment_id"]
    assert isinstance(confirm_id, str)
    confirmation = _read_bytes(args.confirmation)[1]
    feedback = preparation["plan"]["feedback"]
    amendment_body = b""
    preinstalled_state: TaskState | None = None
    if candidate.phase is Phase.CONFIRMED and feedback:
        amendment_body = (
            "## Contributor-bound continuation amendment\n\n"
            + "\n".join(
                f"{index}. {item}" for index, item in enumerate(feedback, start=1)
            )
            + "\n"
        ).encode("utf-8")
        current = _read_state(args.state)
        assert current is not None
        for separator in (b"\n", b"\n\n"):
            suffix = separator + amendment_body
            if not confirmation.endswith(suffix):
                continue
            original = confirmation[: -len(suffix)]
            expected = replace(
                candidate,
                result=None,
                processed_comment_ids=_processed(
                    candidate, preparation["plan"]["processed_comment_ids"]
                ),
                confirmation=Confirmation(
                    candidate.confirmation.version + 1,
                    hashlib.sha256(confirmation).hexdigest(),
                    confirm_id,
                ),
                publication=Publication(None, None, None, None),
            )
            if (
                hashlib.sha256(original).hexdigest()
                == candidate.confirmation.sha256
            ):
                if current == expected:
                    return {
                        "ok": True,
                        "command": "bind-confirmation",
                        "phase": current.phase.value,
                        "confirmation_version": current.confirmation.version,
                        "changed": False,
                        "replayed": True,
                        "dry_run": bool(args.dry_run),
                    }
                if current == candidate:
                    preinstalled_state = expected
                    break
    if preinstalled_state is None and (
        candidate.confirmation.sha256 is None
        or hashlib.sha256(confirmation).hexdigest() != candidate.confirmation.sha256
    ):
        raise InvalidInput("confirmation bytes did not match State")
    if preinstalled_state is not None:
        next_state = preinstalled_state
        confirmation_body = confirmation
    elif candidate.phase is Phase.ASSUMPTIONS:
        next_state = candidate.bind_confirmation(confirm_id)
        confirmation_body = confirmation
    elif candidate.phase is Phase.CONFIRMED:
        if feedback:
            separator = b"\n" if confirmation.endswith(b"\n") else b"\n\n"
            confirmation_body = confirmation + separator + amendment_body
            next_state = replace(
                candidate,
                result=None,
                confirmation=Confirmation(
                    candidate.confirmation.version + 1,
                    hashlib.sha256(confirmation_body).hexdigest(),
                    confirm_id,
                ),
                publication=Publication(None, None, None, None),
            )
            next_state.to_dict()
        elif candidate.confirmation.confirmed_by_comment_id == confirm_id:
            confirmation_body = confirmation
            next_state = replace(candidate, result=None)
            next_state.to_dict()
        else:
            raise InvalidInput("State could not be confirmed")
    else:
        raise InvalidInput("State could not be confirmed")
    next_state = replace(
        next_state,
        processed_comment_ids=_processed(
            next_state, preparation["plan"]["processed_comment_ids"]
        ),
    )
    current = _read_state(args.state)
    assert current is not None
    replayed = current == next_state
    if not replayed and not _current_matches_before(current, preparation):
        raise InvalidInput("preparation was stale")
    _preflight_outputs(args.confirmation, args.state)
    changed = False
    if not args.dry_run and not replayed:
        changed |= _atomic_write(args.confirmation, confirmation_body)
        changed |= _write_state(args.state, next_state)
    return {
        "ok": True,
        "command": "bind-confirmation",
        "phase": next_state.phase.value,
        "confirmation_version": next_state.confirmation.version,
        "changed": changed,
        "replayed": replayed,
        "dry_run": bool(args.dry_run),
    }


def _read_review(
    path: str | None,
    *,
    expected_pass: ReviewPass,
) -> _ReviewInput | None:
    if path is None:
        return None
    _, body = _read_bytes(path)
    raw = _decode_json(body)
    try:
        result = parse_review_result(
            raw,
            expected_pass=expected_pass,
            expected_correction_count=(0 if expected_pass is ReviewPass.INITIAL else 1),
        )
    except AgentResultError:
        raise InvalidInput("review result was invalid") from None
    if type(raw) is not dict:
        raise InvalidInput("review result was invalid")
    return _ReviewInput(raw, result, body)


def _generation_lifecycle(
    generation: GenerationResult,
    initial: ReviewResult | None,
    rereview: ReviewResult | None,
    final_correction: bool,
) -> FinalStatus:
    if type(final_correction) is not bool:
        raise InvalidInput("final correction flag was invalid")
    if generation.status is GenerationStatus.BLOCKED:
        count = generation.correction_count
        if count == 0:
            valid = initial is None and rereview is None and not final_correction
        elif count == 1:
            valid = (
                initial is not None
                and effective_review_decision(initial)
                is ReviewDecision.CHANGES_REQUIRED
                and rereview is None
                and not final_correction
            )
        else:
            valid = (
                initial is not None
                and effective_review_decision(initial)
                is ReviewDecision.CHANGES_REQUIRED
                and rereview is not None
                and effective_review_decision(rereview)
                is ReviewDecision.CHANGES_REQUIRED
                and final_correction
            )
        if not valid:
            raise InvalidInput("blocked generation review lifecycle was invalid")
        return FinalStatus.BLOCKED
    if initial is None:
        raise InvalidInput("ready generation requires an initial review")
    initial_decision = effective_review_decision(initial)
    rereview_decision = (
        None if rereview is None else effective_review_decision(rereview)
    )
    if rereview is not None and initial_decision is not ReviewDecision.CHANGES_REQUIRED:
        raise InvalidInput("unexpected re-review")
    try:
        status = derive_final_status(
            initial_decision,
            rereview_decision,
            final_correction,
        )
    except ValueError:
        raise InvalidInput("review lifecycle was invalid") from None
    if initial_decision in {ReviewDecision.PASS, ReviewDecision.BLOCKED} or rereview is None:
        expected_count = 0
    elif rereview_decision in {ReviewDecision.PASS, ReviewDecision.BLOCKED}:
        expected_count = 1
    else:
        expected_count = 2
    if generation.correction_count != expected_count:
        raise InvalidInput("generation correction count did not match review lifecycle")
    return status


def _generation_inputs(
    args: argparse.Namespace,
) -> _GenerationInputs:
    _, generation_body = _read_bytes(args.generation_result)
    generation_raw = _decode_json(generation_body)
    try:
        generation = parse_generation_result(generation_raw)
    except AgentResultError:
        raise InvalidInput("generation result was invalid") from None
    if type(generation_raw) is not dict:
        raise InvalidInput("generation result was invalid")
    initial_pair = _read_review(args.initial_review, expected_pass=ReviewPass.INITIAL)
    rereview_pair = _read_review(args.rereview, expected_pass=ReviewPass.RE_REVIEW)
    status = _generation_lifecycle(
        generation,
        None if initial_pair is None else initial_pair.result,
        None if rereview_pair is None else rereview_pair.result,
        bool(args.final_correction_performed),
    )
    return _GenerationInputs(
        generation_raw,
        generation,
        generation_body,
        initial_pair,
        rereview_pair,
        status,
    )


def _read_durable_review(
    path: str | None,
    *,
    state: TaskState,
    expected_pass: ReviewPass,
) -> _ReviewInput | None:
    if path is None:
        return None
    _, body = _read_bytes(path)
    raw = _decode_json(body)
    try:
        result = parse_durable_review_result(
            raw,
            state=state,
            expected_pass=expected_pass,
            expected_correction_count=(0 if expected_pass is ReviewPass.INITIAL else 1),
        )
    except AgentResultError:
        raise InvalidInput("durable review result was invalid") from None
    if type(raw) is not dict:
        raise InvalidInput("durable review result was invalid")
    return _ReviewInput(raw, result, body)


def _durable_generation_inputs(
    args: argparse.Namespace,
    *,
    state: TaskState,
) -> _GenerationInputs:
    _, generation_body = _read_bytes(args.generation_result)
    generation_raw = _decode_json(generation_body)
    try:
        generation = parse_durable_generation_result(generation_raw, state=state)
    except AgentResultError:
        raise InvalidInput("durable generation result was invalid") from None
    if type(generation_raw) is not dict:
        raise InvalidInput("durable generation result was invalid")
    initial_pair = _read_durable_review(
        args.initial_review,
        state=state,
        expected_pass=ReviewPass.INITIAL,
    )
    rereview_pair = _read_durable_review(
        args.rereview,
        state=state,
        expected_pass=ReviewPass.RE_REVIEW,
    )
    status = _generation_lifecycle(
        generation,
        None if initial_pair is None else initial_pair.result,
        None if rereview_pair is None else rereview_pair.result,
        bool(args.final_correction_performed),
    )
    return _GenerationInputs(
        generation_raw,
        generation,
        generation_body,
        initial_pair,
        rereview_pair,
        status,
    )


def _build_blocked_reply(
    args: argparse.Namespace, runtime: Runtime
) -> dict[str, object]:
    del runtime
    state = _read_state(args.state)
    assert state is not None
    if state.phase is not Phase.CONFIRMED or state.result is not FinalStatus.BLOCKED:
        raise InvalidInput("blocked reply State was ineligible")
    inputs = _generation_inputs(args)
    if inputs.status is not FinalStatus.BLOCKED:
        raise InvalidInput("generation lifecycle was not blocked")

    blocker_kind = BlockerKind.INTERNAL
    reports: list[str] = []
    source_body = inputs.body
    reports.append(_render_generation_result(inputs.result))
    if args.validation_report is not None:
        _validation_report(args.validation_report, state=state)
    if inputs.result.status is GenerationStatus.BLOCKED:
        blocker_kind = inputs.result.blocker_kind
    else:
        blocking_review = None
        if inputs.initial is not None:
            reports.append(_render_review_result(inputs.initial.result))
        if inputs.rereview is not None:
            reports.append(_render_review_result(inputs.rereview.result))
        if (
            inputs.rereview is not None
            and inputs.rereview.result.decision is ReviewDecision.BLOCKED
        ):
            blocking_review = inputs.rereview
        elif (
            inputs.initial is not None
            and inputs.initial.result.decision is ReviewDecision.BLOCKED
        ):
            blocking_review = inputs.initial
        if blocking_review is not None:
            blocker_kind = blocking_review.result.blocker_kind
            source_body = blocking_review.body

    kind = "internal-blocked"
    try:
        text = validate_contributor_text("\n\n---\n\n".join(reports))
    except PublicReplyError:
        raise InvalidInput("blocked reply was invalid") from None
    if blocker_kind is BlockerKind.CONTRIBUTOR_INPUT:
        kind = "blocked"

    artifact = {
        "schema": 1,
        "kind": kind,
        "discussion_node_id": state.source.discussion_node_id,
        "confirmation_version": state.confirmation.version,
        "source_result_sha256": hashlib.sha256(source_body).hexdigest(),
        "text": text,
    }
    body = _json_bytes(artifact)
    changed = _atomic_write(args.output, body)
    return {
        "ok": True,
        "command": "build-blocked-reply",
        "kind": kind,
        "changed": changed,
        "reply_artifact_sha256": hashlib.sha256(body).hexdigest(),
    }


def _display_text(value: str) -> str:
    return value if value.strip() else "None"


def _render_blocker_contract(result: GenerationResult | ReviewResult) -> list[str]:
    basis = result.blocker_basis
    resolutions = (
        "\n".join(f"- {item}" for item in basis.material_resolutions)
        if basis.material_resolutions
        else "None"
    )
    return [
        f"- Blocker kind: `{result.blocker_kind.value}`",
        f"- Decision category: `{result.decision_category.value}`",
        f"- Contract area: `{result.contract_area.value}`",
        "",
        "### Blocker report",
        "",
        _display_text(result.public_blocker),
        "",
        "### Blocker basis",
        "",
        f"- Proposal gap or contradiction: {_display_text(basis.proposal_gap_or_contradiction)}",
        f"- Official evidence gap: {_display_text(basis.official_evidence_gap)}",
        "- Material resolutions:",
        resolutions,
        f"- No-default reason: {_display_text(basis.no_default_reason)}",
        f"- Contributor question: {_display_text(basis.public_question)}",
        f"- Decision impact: {_display_text(basis.decision_impact)}",
    ]


def _render_generation_result(result: GenerationResult) -> str:
    return "\n".join(
        [
            "## Generation result",
            "",
            f"- Slug: `{result.slug}`",
            f"- Status: `{result.status.value}`",
            *_render_blocker_contract(result),
            "",
            "### Generation summary",
            "",
            result.summary,
        ]
    )


def _render_review_result(result: ReviewResult) -> str:
    lines = [
        f"## Independent review — {result.review_pass.value}",
        "",
        f"- Decision: `{result.decision.value}`",
        *_render_blocker_contract(result),
        "",
        "### Findings",
    ]
    if result.findings:
        for finding in result.findings:
            lines.extend(
                [
                    "",
                    f"- Severity: `{finding.severity.value}`",
                    f"  - Evidence: {finding.evidence}",
                    f"  - Requirement: {finding.requirement}",
                    f"  - Required correction: {finding.required_correction}",
                ]
            )
    else:
        lines.extend(["", "None"])
    lines.extend(["", "### Checks rerun", ""])
    lines.extend(f"- {item}" for item in result.checks_rerun)
    lines.extend(["", "### Residual risks", ""])
    lines.extend(f"- {item}" for item in result.residual_risks)
    return "\n".join(lines)


def _nullable_attested_hash(value: object, field: str) -> str | None:
    if value is None:
        return None
    digest = _string(value, field)
    if _SHA256.fullmatch(digest) is None:
        raise InvalidInput("validation attestation hash was invalid")
    return digest


def _attested_check(value: object, field: str) -> _AttestedCheck:
    item = _exact(value, _ATTESTED_CHECK_KEYS, field)
    command = _string(item["command"], field)
    if len(command) > 20_000 or any(character in command for character in "\r\n\x00"):
        raise InvalidInput("validation attestation command was invalid")
    result = _string(item["result"], field)
    if result not in {"PASS", "FAIL", "NOT_RUN"}:
        raise InvalidInput("validation attestation result was invalid")
    return _AttestedCheck(command, result)


def _validation_findings(values: object) -> tuple[int, int]:
    if type(values) is not list:
        raise InvalidInput("validation findings were invalid")
    errors = warnings = 0
    for value in values:
        finding = _exact(value, _VALIDATION_FINDING_KEYS, "validation finding")
        severity = _string(finding["severity"], "validation finding severity")
        if severity not in {"ERROR", "WARNING"}:
            raise InvalidInput("validation finding severity was invalid")
        for field in ("code", "path", "message"):
            _string(finding[field], "validation finding " + field)
        errors += severity == "ERROR"
        warnings += severity == "WARNING"
    return errors, warnings


def _science_validation_report(value: object) -> dict[str, Any]:
    # Only the trusted X state selects this schema. A report's own profile
    # cannot switch a General job to Science, or remove active findings.
    if type(value) is not dict:
        raise InvalidInput("invalid Science validation report")
    profile = value.get("profile")
    if profile is None:
        item = _exact(value, _SCIENCE_REPORT_KEYS, "Science validation report")
        if item.get("ok") is not False or type(item.get("errors")) is not int or item["errors"] < 1:
            raise InvalidInput("unidentified Science profile did not fail")
    elif profile == "benchmark":
        item = _exact(value, _SCIENCE_REPORT_KEYS | {"science"}, "Science validation report")
        report = _exact(item["science"], frozenset({"profile", "science_track", "proposal_sha256", "score_direction"}), "Benchmark validation report")
        if report["profile"] != "benchmark" or report["science_track"] != "benchmark":
            raise InvalidInput("Benchmark profile did not match")
        digest = _nullable_attested_hash(report["proposal_sha256"], "Benchmark proposal digest")
        if report["score_direction"] not in (None, "maximize", "minimize"):
            raise InvalidInput("Benchmark metric direction was invalid")
        if item.get("ok") is True and (digest is None or report["score_direction"] is None):
            raise InvalidInput("passing Benchmark report lacks a proposal or metric direction")
    elif profile == "public":
        item = _exact(value, _SCIENCE_REPORT_KEYS | {"public_science"}, "Science validation report")
        report = item["public_science"]
        keys = _PUBLIC_SCIENCE_KEYS
        if type(report) is dict and "contract_sha256" in report:
            keys = keys | {"contract_sha256"}
        if type(report) is dict:
            keys = keys | ({"science_track", "score_direction", "judge_visibility"} & report.keys())
        report = _exact(report, keys, "public Science validation report")
        if "judge_visibility" in report and report["judge_visibility"] not in ("public", "hidden"):
            raise InvalidInput("Science Judge visibility was invalid")
        if "science_track" in report and report["science_track"] not in (None, "scientific_discovery", "benchmark"):
            raise InvalidInput("Science track was invalid")
        if "score_direction" in report and report["score_direction"] != "maximize":
            raise InvalidInput("Science score direction was invalid")
        if item.get("ok") is True and "science_track" in report and report["science_track"] is None:
            raise InvalidInput("passing Science report has no track")
        if report["profile"] != "public":
            raise InvalidInput("Science profile did not match")
        ids, count = report["ids"], report["rubric_count"]
        if type(ids) is not list or type(count) is not int or count != len(ids):
            raise InvalidInput("Science rubric count was invalid")
        for identifier in ids:
            _string(identifier, "Science rubric ID")
        if len(set(ids)) != len(ids):
            raise InvalidInput("Science rubric IDs were not unique")
        if "contract_sha256" in report:
            if _nullable_attested_hash(report["contract_sha256"], "Science contract digest") is None:
                raise InvalidInput("Science contract digest was invalid")
        library = _exact(report["judge_library"], frozenset({"version", "sha256", "accepted", "checked_against"}), "Science Judge library")
        if library["version"] is not None:
            _string(library["version"], "Science Judge version")
        _nullable_attested_hash(library["sha256"], "Science Judge digest")
        if library["accepted"] is not None and type(library["accepted"]) is not bool:
            raise InvalidInput("Science Judge acceptance was invalid")
        checked_against = _string(library["checked_against"], "Science Judge source")
        if checked_against not in {"tests/science_judge.py", "assets/science_judge.py"}:
            raise InvalidInput("Science Judge source was invalid")
        sources = _exact(report["sources"], frozenset({"entries", "unresolved"}), "Science sources")
        if any(type(number) is not int or number < 0 for number in sources.values()) or sources["unresolved"] > sources["entries"]:
            raise InvalidInput("Science source counts were invalid")
        if type(report["rsi_agent_calls"]) is not list:
            raise InvalidInput("Science model call paths were invalid")
        for path in report["rsi_agent_calls"]:
            _string(path, "Science model call path")
    else:
        raise InvalidInput("unsupported Science validation profile")
    # Superseded General diagnostics remain evidence, not current failures.
    _validation_findings(item["superseded"])
    return item


def _validation_report(
    path: object, *, state: TaskState,
) -> tuple[str, int, str, str]:
    _, body = _read_bytes(path)
    digest = hashlib.sha256(body).hexdigest()
    raw = _decode_json(body)
    item = (_science_validation_report(raw)
            if state.source.repository == "OpenRSI-Foundation/OpenRSI-X"
            else _exact(raw, _VALIDATION_REPORT_KEYS, "validation report"))
    if type(item["ok"]) is not bool:
        raise InvalidInput("validation report result was invalid")
    _string(item["task_dir"], "validation report task directory")
    errors = item["errors"]
    warnings = item["warnings"]
    if (
        type(errors) is not int
        or errors < 0
        or type(warnings) is not int
        or warnings < 0
        or type(item["findings"]) is not list
    ):
        raise InvalidInput("validation report counts were invalid")
    error_findings, warning_findings = _validation_findings(item["findings"])
    if errors != error_findings or warnings != warning_findings:
        raise InvalidInput("validation report finding counts did not match")
    compiler = _exact(
        item["compiler"], _VALIDATION_COMPILER_KEYS, "validation compiler result"
    )
    compiler_status = _string(compiler["status"], "validation compiler status")
    if compiler_status not in {"passed", "failed", "not-requested"}:
        raise InvalidInput("validation compiler status was invalid")
    _string(compiler["detail"], "validation compiler detail", allow_empty=True)
    expected_ok = errors == 0 and compiler_status != "failed"
    if item["ok"] is not expected_ok:
        raise InvalidInput("validation report result was inconsistent")
    static_result = "PASS" if errors == 0 else "FAIL"
    compiler_result = {
        "passed": "PASS",
        "failed": "FAIL",
        "not-requested": "NOT_RUN",
    }[compiler_status]
    return digest, (0 if item["ok"] else 1), static_result, compiler_result


def _validation_attestation(
    args: argparse.Namespace,
    inputs: _GenerationInputs,
    *,
    state: TaskState,
) -> _ValidationAttestation:
    expected = _string(
        args.expected_validation_attestation_sha256,
        "validation attestation digest",
    )
    if _SHA256.fullmatch(expected) is None:
        raise InvalidInput("validation attestation digest was invalid")
    _, body = _read_bytes(args.validation_attestation)
    digest = hashlib.sha256(body).hexdigest()
    if digest != expected:
        raise InvalidInput("validation attestation digest did not match")
    item = _exact(_decode_json(body), _ATTESTATION_KEYS, "validation attestation")
    if type(item["schema"]) is not int or item["schema"] != 1:
        raise InvalidInput("validation attestation schema was invalid")
    public_commit = _string(item["public_commit"], "attested Public commit")
    if _COMMIT.fullmatch(public_commit) is None:
        raise InvalidInput("attested Public commit was invalid")
    task_hash = _nullable_attested_hash(
        item["task_tree_sha256"], "attested task tree hash"
    )
    generation_hash = _nullable_attested_hash(
        item["generation_result_sha256"], "attested generation hash"
    )
    initial_hash = _nullable_attested_hash(
        item["initial_review_sha256"], "attested initial review hash"
    )
    rereview_hash = _nullable_attested_hash(
        item["rereview_sha256"], "attested re-review hash"
    )
    if (
        generation_hash != hashlib.sha256(inputs.body).hexdigest()
        or initial_hash
        != (
            None
            if inputs.initial is None
            else hashlib.sha256(inputs.initial.body).hexdigest()
        )
        or rereview_hash
        != (
            None
            if inputs.rereview is None
            else hashlib.sha256(inputs.rereview.body).hexdigest()
        )
        or type(item["final_correction_performed"]) is not bool
        or item["final_correction_performed"]
        is not bool(args.final_correction_performed)
        or type(item["correction_count"]) is not int
        or item["correction_count"] != inputs.result.correction_count
    ):
        raise InvalidInput("validation attestation binding was invalid")
    static_check = _attested_check(item["static_validation"], "static validation")
    compiler_check = _attested_check(
        item["compiler_validation"], "compiler validation"
    )
    report_digest, report_exit, static_result, compiler_result = _validation_report(
        args.validation_report, state=state
    )
    report_hash = _nullable_attested_hash(
        item["validation_report_sha256"], "attested validation report hash"
    )
    if (
        report_hash != report_digest
        or type(item["validation_exit_code"]) is not int
        or item["validation_exit_code"] != report_exit
        or static_check.result != static_result
        or compiler_check.result != compiler_result
    ):
        raise InvalidInput("validation report attestation did not match")
    if inputs.status in {
        FinalStatus.PASS,
        FinalStatus.REVIEWED_WITH_FINAL_CORRECTIONS,
    }:
        _, current_hash = validate_generated_tree_hash(
            args.output_root,
            inputs.result.slug,
        )
        if (
            task_hash != current_hash
            or static_check.result != "PASS"
            or compiler_check.result != "PASS"
        ):
            raise InvalidInput("validation attestation did not match ready task")
    else:
        _explicit_path(args.output_root)
        if task_hash is not None:
            task = _explicit_path(args.output_root) / inputs.result.slug
            if not task.is_dir() or task_tree_hash(task) != task_hash:
                raise InvalidInput("blocked validation task hash did not match")
    assert report_hash is not None
    return _ValidationAttestation(
        digest,
        task_hash,
        report_hash,
        report_exit,
        static_check,
        compiler_check,
        public_commit,
    )


def _apply_generation(args: argparse.Namespace, runtime: Runtime) -> dict[str, object]:
    state = _read_state(args.state)
    assert state is not None
    inputs = _generation_inputs(args)
    attestation = _validation_attestation(
        args,
        inputs,
        state=state,
    )
    if attestation.public_commit != state.public.commit:
        raise InvalidInput("validation attestation Public commit did not match State")
    if inputs.status in {FinalStatus.PASS, FinalStatus.REVIEWED_WITH_FINAL_CORRECTIONS}:
        next_state = replace(state, phase=Phase.PUBLISHING, result=inputs.status)
    else:
        next_state = replace(
            state,
            phase=Phase.CONFIRMED,
            result=FinalStatus.BLOCKED,
            publication=Publication(None, None, None, None),
        )
    next_state.to_dict()
    review_ledger = {
        "schema": 1,
        "initial": None if inputs.initial is None else inputs.initial.raw,
        "rereview": None if inputs.rereview is None else inputs.rereview.raw,
        "final_correction_performed": bool(args.final_correction_performed),
    }
    generation_bytes = inputs.body
    review_bytes = _json_bytes(review_ledger)
    state_replayed = state == next_state
    replayed = state_replayed
    if state_replayed:
        try:
            replayed = (
                _read_bytes(args.generation_ledger_out)[1] == generation_bytes
                and _read_bytes(args.review_ledger_out)[1] == review_bytes
            )
        except InvalidInput:
            replayed = False
    if not state_replayed and (
        state.phase is not Phase.CONFIRMED or state.result is not None
    ):
        raise InvalidInput("generation State was stale or ineligible")
    _preflight_outputs(
        args.generation_ledger_out,
        args.review_ledger_out,
        args.state,
    )
    changed = False
    if not args.dry_run:
        changed |= _atomic_write(args.generation_ledger_out, generation_bytes)
        changed |= _atomic_write(args.review_ledger_out, review_bytes)
        changed |= _write_state(args.state, next_state)
    return {
        "ok": True,
        "command": "apply-generation",
        "result": inputs.status.value,
        "phase": next_state.phase.value,
        "changed": changed,
        "replayed": replayed,
        "dry_run": bool(args.dry_run),
        "task_tree_sha256": attestation.task_tree_sha256,
        "validation_attestation_sha256": attestation.sha256,
    }


def _read_publication_binding(
    path: object, expected_sha256: object
) -> PublicationAuthorityBinding:
    expected = _string(expected_sha256, "publication binding digest")
    if _SHA256.fullmatch(expected) is None:
        raise InvalidInput("publication binding digest was invalid")
    _, body = _read_bytes(path)
    if hashlib.sha256(body).hexdigest() != expected:
        raise InvalidInput("publication binding digest did not match")
    try:
        binding = PublicationAuthorityBinding.from_dict(_decode_json(body))
    except (TypeError, ValueError):
        raise InvalidInput("publication binding was invalid") from None
    if body != _json_bytes(binding.to_dict()):
        raise InvalidInput("publication binding was not canonical")
    return binding


def _build_publication_binding(
    args: argparse.Namespace, runtime: Runtime
) -> dict[str, object]:
    del runtime
    state = _read_state(args.state)
    assert state is not None
    comments = _read_comments_artifact(args.comments)
    viewer = _string(args.viewer_login, "viewer login")
    attestation = _string(
        args.validation_attestation_sha256, "validation attestation digest"
    )
    task_hash = _string(args.task_tree_sha256, "task tree digest")
    if _SHA256.fullmatch(attestation) is None or _SHA256.fullmatch(task_hash) is None:
        raise InvalidInput("publication binding digest was invalid")
    try:
        binding = build_publication_authority_binding(
            state=state,
            comments=comments,
            viewer_login=viewer,
            validation_attestation_sha256=attestation,
            task_tree_sha256=task_hash,
        )
    except (TypeError, ValueError):
        raise InvalidInput("publication authority source snapshot was invalid") from None
    body = _json_bytes(binding.to_dict())
    changed = _atomic_write(args.output, body)
    return {
        "ok": True,
        "command": "build-publication-binding",
        "changed": changed,
        "binding_sha256": hashlib.sha256(body).hexdigest(),
    }


def _inspect_publication(
    args: argparse.Namespace, runtime: Runtime
) -> dict[str, object]:
    del runtime
    state = _read_state(args.state)
    assert state is not None
    binding = _read_publication_binding(args.binding, args.expected_binding_sha256)
    expected_public = _string(args.expected_public_commit, "expected Public commit")
    if _COMMIT.fullmatch(expected_public) is None:
        raise InvalidInput("expected Public commit was invalid")
    try:
        _, generation_body = _read_bytes(args.generation_result)
        generation = parse_durable_generation_result(
            _decode_json(generation_body),
            state=state,
        )
        _, attestation_body = _read_bytes(args.validation_attestation)
        attestation_digest = hashlib.sha256(attestation_body).hexdigest()
        attestation = _decode_json(attestation_body)
        legacy_attestation = (
            type(attestation) is dict
            and set(attestation)
            == _ATTESTATION_KEYS | {"private_run_corpus_sha256"}
            and state.skills.commit == AUTOMATIC_FLOW_BASE_SKILLS_COMMIT
            and state.phase in {Phase.PUBLISHING, Phase.PUBLISHED}
            and state.result
            in {FinalStatus.PASS, FinalStatus.REVIEWED_WITH_FINAL_CORRECTIONS}
        )
        if not legacy_attestation:
            attestation = _exact(
                attestation,
                _ATTESTATION_KEYS,
                "validation attestation",
            )
        else:
            legacy_digest = _string(
                attestation["private_run_corpus_sha256"],
                "legacy attested corpus digest",
            )
            if _SHA256.fullmatch(legacy_digest) is None:
                raise InvalidInput("validation attestation binding was invalid")
        attested_public = _string(
            attestation["public_commit"], "attested Public commit"
        )
        attested_tree = _nullable_attested_hash(
            attestation["task_tree_sha256"], "attested task tree hash"
        )
        attested_generation = _nullable_attested_hash(
            attestation["generation_result_sha256"],
            "attested generation hash",
        )
        inspection = inspect_publication(
            state,
            slug=generation.slug,
            task_tree_sha256=binding.task_tree_sha256,
        )
    except (AgentResultError, InvalidInput, TypeError, ValueError):
        raise InvalidInput("durable publication inputs were invalid") from None
    if (
        binding.public_commit != state.public.commit
        or state.public.commit != expected_public
        or attested_public != expected_public
        or attestation_digest != binding.validation_attestation_sha256
        or attested_tree != binding.task_tree_sha256
        or attested_generation != hashlib.sha256(generation_body).hexdigest()
        or type(attestation["schema"]) is not int
        or attestation["schema"] != 1
        or generation.status is not GenerationStatus.READY
    ):
        raise InvalidInput("durable publication binding did not match State")
    reservation_sha256 = ""
    reservation_present = state.publication.repository_id is not None
    if reservation_present:
        reservation = RepositoryReservation(
            schema=1,
            repository_name=inspection.repository_name,
            repository_id=state.publication.repository_id,
            repository_url=state.publication.repository_url,
            task_tree_sha256=inspection.task_tree_sha256,
            publication_key=publication_key(
                state, generation.slug, inspection.task_tree_sha256
            ),
        )
        body = _json_bytes(reservation.to_dict())
        _atomic_write(args.reservation_out, body)
        reservation_sha256 = hashlib.sha256(body).hexdigest()
    return {
        "ok": True,
        "command": "inspect-publication",
        "action": inspection.action.value,
        "repository_name": inspection.repository_name,
        "slug": generation.slug,
        "task_tree_sha256": inspection.task_tree_sha256,
        "validation_attestation_sha256": attestation_digest,
        "public_commit": inspection.public_commit,
        "binding_sha256": _string(args.expected_binding_sha256, "binding digest"),
        "reservation_present": reservation_present,
        "reservation_sha256": reservation_sha256,
    }


def _publication_preflight(
    args: argparse.Namespace, runtime: Runtime
) -> dict[str, object]:
    state = _read_state(args.state)
    assert state is not None
    binding = _read_publication_binding(args.binding, args.expected_binding_sha256)
    public_commit = _string(args.expected_public_commit, "expected Public commit")
    attestation = _string(
        args.expected_validation_attestation_sha256,
        "expected validation attestation digest",
    )
    task_hash = _string(args.expected_task_tree_sha256, "expected task tree digest")
    if (
        _COMMIT.fullmatch(public_commit) is None
        or _SHA256.fullmatch(attestation) is None
        or _SHA256.fullmatch(task_hash) is None
    ):
        raise InvalidInput("publication preflight binding was invalid")
    try:
        client, viewer = _discussion_client(runtime)
        discussion = client.fetch_discussion(
            state.source.discussion_number,
            expected_node_id=state.source.discussion_node_id,
        )
        comments = client.fetch_all_comments(
            discussion,
            triggering_node_id=binding.confirm_node_id,
            allow_missing_trigger=True,
        )
        authorized_actors = _current_authorized_actors(
            discussion,
            client.fetch_organization_owners("OpenRSI-Foundation"),
        )
        status = evaluate_publication_authority(
            state=state,
            binding=binding,
            discussion=discussion,
            comments=comments,
            viewer_login=viewer,
            authorized_actors=authorized_actors,
            validation_attestation_sha256=attestation,
            task_tree_sha256=task_hash,
            public_commit=public_commit,
        )
    except Exception as error:  # noqa: BLE001 - preserve typed transport failures only.
        transient = _find_retryable(error)
        if transient is not None:
            raise transient from None
        status = AuthorityStatus.TRANSIENT_FAILURE
    if status is AuthorityStatus.AUTHORIZED and getattr(args, "proposal_out", None):
        _preflight_output(args.proposal_out)
        _atomic_write(args.proposal_out, discussion.body.encode("utf-8"))
        _make_output_read_only(args.proposal_out)
    return {
        "ok": True,
        "command": "publication-preflight",
        "status": status.value,
        "authorized": status is AuthorityStatus.AUTHORIZED,
        "binding_sha256": _string(args.expected_binding_sha256, "binding digest"),
    }


def _invalidate_publication(
    args: argparse.Namespace, runtime: Runtime
) -> dict[str, object]:
    del runtime
    state = _read_state(args.state)
    assert state is not None
    try:
        updated = invalidate_publication_authority(state, args.status)
    except (TypeError, ValueError):
        raise InvalidInput("publication authority invalidation was not eligible") from None
    changed = _write_state(args.state, updated)
    return {
        "ok": True,
        "command": "invalidate-publication",
        "status": args.status,
        "phase": updated.phase.value,
        "changed": changed,
    }


def _manifest_dict(manifest: AssemblyManifest) -> dict[str, object]:
    manifest_skill_hashes(manifest)
    result = {
        "schema": manifest.schema,
        "repository_root": str(manifest.repository_root),
        "slug": manifest.slug,
        "task_tree_sha256": manifest.task_tree_sha256,
        "validator_tree_sha256": manifest.validator_tree_sha256,
        "runner_tree_sha256": manifest.runner_tree_sha256,
        "harness_tree_sha256": manifest.harness_tree_sha256,
        "readme_base64": base64.b64encode(manifest.readme_bytes).decode("ascii"),
        "provenance_base64": base64.b64encode(manifest.provenance_bytes).decode(
            "ascii"
        ),
    }
    if manifest.schema in {2, 3}:
        result.update(
            cluster_validator_tree_sha256=manifest.cluster_validator_tree_sha256,
            cluster_runner_tree_sha256=manifest.cluster_runner_tree_sha256,
        )
    return result


def _manifest(path: object) -> AssemblyManifest:
    value = _read_json(path, maximum=_MAX_MANIFEST_BYTES)
    if (
        type(value) is not dict
        or type(value.get("schema")) is not int
        or value["schema"] not in {1, 2, 3}
    ):
        raise InvalidInput("publication manifest schema was invalid")
    schema = value["schema"]
    cluster_fields = ("cluster_validator_tree_sha256", "cluster_runner_tree_sha256")
    item = _exact(
        value,
        _MANIFEST_KEYS | (set(cluster_fields) if schema in {2, 3} else set()),
        "publication manifest",
    )
    root = _explicit_path(_string(item["repository_root"], "repository root"))
    slug = _string(item["slug"], "slug")
    try:
        repository_name(slug, 1)
    except ValueError:
        raise InvalidInput("manifest slug was invalid") from None
    hashes = []
    for field in (
        "task_tree_sha256",
        "validator_tree_sha256",
        "runner_tree_sha256",
        "harness_tree_sha256",
    ) + (cluster_fields if schema in {2, 3} else ()):
        digest = _string(item[field], field)
        if _SHA256.fullmatch(digest) is None:
            raise InvalidInput("manifest hash was invalid")
        hashes.append(digest)
    bodies: list[bytes] = []
    for field in ("readme_base64", "provenance_base64"):
        encoded = _string(item[field], field)
        try:
            body = base64.b64decode(encoded, validate=True)
        except (ValueError, binascii.Error):
            raise InvalidInput("manifest content binding was invalid") from None
        if not body or len(body) > _MAX_MANIFEST_MEMBER_BYTES:
            raise InvalidInput("manifest content binding was invalid")
        bodies.append(body)
    return AssemblyManifest(
        root,
        slug,
        hashes[0],
        hashes[1],
        hashes[2],
        hashes[3],
        bodies[0],
        bodies[1],
        schema=schema,
        cluster_validator_tree_sha256=hashes[4] if schema in {2, 3} else None,
        cluster_runner_tree_sha256=hashes[5] if schema in {2, 3} else None,
    )


def _regular_file(path: Path) -> bool:
    try:
        metadata = os.stat(path, follow_symlinks=False)
        return stat.S_ISREG(metadata.st_mode) and metadata.st_nlink == 1
    except OSError:
        return False


def _regular_directory(path: Path) -> bool:
    try:
        return stat.S_ISDIR(os.stat(path, follow_symlinks=False).st_mode)
    except OSError:
        return False


def _validate_local_manifest(
    manifest: AssemblyManifest,
    state: TaskState,
    *,
    validation_attestation_sha256: str | None = None,
) -> None:
    if not _regular_directory(manifest.repository_root):
        raise InvalidInput("assembled repository was invalid")
    # Keep the CLI's bounded reads before the shared publication checks.
    for relative in ("README.md", ".rsi/provenance.json"):
        _read_bytes(
            str(manifest.repository_root / relative),
            maximum=_MAX_MANIFEST_MEMBER_BYTES,
        )
    try:
        provenance, _ = _validate_assembled(
            manifest.repository_root,
            manifest.slug,
            state,
            manifest,
        )
    except PublisherError:
        raise InvalidInput("assembled repository did not match manifest") from None
    if (
        validation_attestation_sha256 is not None
        and provenance["validation_attestation_sha256"] != validation_attestation_sha256
    ):
        raise InvalidInput("manifest provenance did not match State")


def _assembly_review_args(
    args: argparse.Namespace,
    *,
    state: TaskState,
) -> _GenerationInputs:
    inputs = _durable_generation_inputs(args, state=state)
    if inputs.result.status is not GenerationStatus.READY or inputs.initial is None:
        raise InvalidInput("only ready generation may be assembled")
    return inputs


def _assemble_publication(args: argparse.Namespace, runtime: Runtime) -> dict[str, object]:
    state = _read_state(args.state)
    assert state is not None
    if state.phase is not Phase.PUBLISHING or state.result not in {
        FinalStatus.PASS,
        FinalStatus.REVIEWED_WITH_FINAL_CORRECTIONS,
    }:
        raise InvalidInput("State was not publication eligible")
    inputs = _assembly_review_args(args, state=state)
    project = _explicit_path(args.private_project_root)
    if project.resolve() != runtime.project_root():
        raise InvalidInput("private project root did not match trusted checkout")
    public_project = _explicit_path(args.public_project_root)
    attestation = _validation_attestation(
        args,
        inputs,
        state=state,
    )
    if attestation.public_commit != state.public.commit:
        raise InvalidInput("validation attestation Public commit did not match State")
    expected_task_hash = _string(args.expected_task_tree_sha256, "expected task hash")
    if (
        _SHA256.fullmatch(expected_task_hash) is None
        or attestation.task_tree_sha256 != expected_task_hash
    ):
        raise InvalidInput("expected task hash did not match attestation")
    if (
        inputs.status
        not in {FinalStatus.PASS, FinalStatus.REVIEWED_WITH_FINAL_CORRECTIONS}
        or state.phase is not Phase.PUBLISHING
        or state.result is not inputs.status
    ):
        raise InvalidInput("State was not publication eligible")
    destination = _explicit_path(args.destination, may_not_exist=True)
    manifest_path = _explicit_path(args.manifest_out, may_not_exist=True)
    assert attestation.task_tree_sha256 is not None
    if destination.exists() or manifest_path.exists():
        if not destination.exists() or not manifest_path.exists():
            raise InvalidInput("partial publication assembly existed")
        manifest = _manifest(str(manifest_path))
        if manifest.repository_root != destination or manifest.slug != inputs.result.slug:
            raise InvalidInput("existing publication manifest did not match")
        _validate_local_manifest(
            manifest,
            state,
            validation_attestation_sha256=attestation.sha256,
        )
        if manifest.task_tree_sha256 != expected_task_hash:
            raise InvalidInput("existing assembly did not match attested tree")
        return {
            "ok": True,
            "command": "assemble-publication",
            "assembled": True,
            "replayed": True,
            "dry_run": bool(args.dry_run),
            "task_tree_sha256": manifest.task_tree_sha256,
            "validator_tree_sha256": manifest.validator_tree_sha256,
            "runner_tree_sha256": manifest.runner_tree_sha256,
            "harness_tree_sha256": manifest.harness_tree_sha256,
            **(
                {
                    "bundle_schema": manifest.schema,
                    "cluster_validator_tree_sha256": manifest.cluster_validator_tree_sha256,
                    "cluster_runner_tree_sha256": manifest.cluster_runner_tree_sha256,
                }
                if manifest.schema in {2, 3}
                else {}
            ),
        }
    _preflight_output(args.manifest_out)
    preflight = preflight_repository_assembly(
        args.output_root,
        inputs.result.slug,
        project,
        destination,
        public_project_root=public_project,
        state=state,
        static_validation=attestation.static_validation.result,
        compiler_validation=attestation.compiler_validation.result,
        validation_attestation_sha256=attestation.sha256,
        initial_review_decision=effective_review_decision(
            inputs.initial.result
        ).value,
        rereview_decision=(
            None
            if inputs.rereview is None
            else effective_review_decision(inputs.rereview.result).value
        ),
        correction_count=inputs.result.correction_count,
    )
    if preflight.task_tree_sha256 != expected_task_hash:
        raise InvalidInput("assembly preflight did not match attested tree")
    if args.dry_run:
        repository_name(inputs.result.slug, state.source.discussion_number)
        return {
            "ok": True,
            "command": "assemble-publication",
            "assembled": False,
            "validated": True,
            "dry_run": True,
            "task_tree_sha256": preflight.task_tree_sha256,
            "validator_tree_sha256": preflight.validator_tree_sha256,
            "runner_tree_sha256": preflight.runner_tree_sha256,
            "harness_tree_sha256": preflight.harness_tree_sha256,
            **(
                {
                    "bundle_schema": preflight.schema,
                    "cluster_validator_tree_sha256": preflight.cluster_validator_tree_sha256,
                    "cluster_runner_tree_sha256": preflight.cluster_runner_tree_sha256,
                }
                if preflight.schema in {2, 3}
                else {}
            ),
        }
    manifest = assemble_repository(
        args.output_root,
        inputs.result.slug,
        project,
        destination,
        public_project_root=public_project,
        state=state,
        static_validation=attestation.static_validation.result,
        compiler_validation=attestation.compiler_validation.result,
        validation_attestation_sha256=attestation.sha256,
        initial_review_decision=effective_review_decision(
            inputs.initial.result
        ).value,
        rereview_decision=(
            None
            if inputs.rereview is None
            else effective_review_decision(inputs.rereview.result).value
        ),
        correction_count=inputs.result.correction_count,
    )
    _atomic_write(str(manifest_path), _json_bytes(_manifest_dict(manifest)))
    return {
        "ok": True,
        "command": "assemble-publication",
        "assembled": True,
        "replayed": False,
        "dry_run": False,
        "task_tree_sha256": manifest.task_tree_sha256,
        "validator_tree_sha256": manifest.validator_tree_sha256,
        "runner_tree_sha256": manifest.runner_tree_sha256,
        "harness_tree_sha256": manifest.harness_tree_sha256,
        "bundle_schema": manifest.schema,
        "cluster_validator_tree_sha256": manifest.cluster_validator_tree_sha256,
        "cluster_runner_tree_sha256": manifest.cluster_runner_tree_sha256,
    }


def _publication_matches(state: TaskState, manifest: AssemblyManifest) -> bool:
    expected_name = repository_name(manifest.slug, state.source.discussion_number)
    publication = state.publication
    return (
        state.phase is Phase.PUBLISHED
        and publication.repository_name == expected_name
        and publication.repository_id is not None
        and publication.repository_url == f"https://github.com/OpenRSI-Foundation/{expected_name}"
        and publication.task_tree_sha256 == manifest.task_tree_sha256
    )


def _published_result(value: object, state: TaskState, manifest: AssemblyManifest) -> PublishedRepository:
    if type(value) is not PublishedRepository:
        raise OperationFailure("Publisher returned an invalid result")
    expected_name = repository_name(manifest.slug, state.source.discussion_number)
    if (
        value.name != expected_name
        or not value.repository_id.isdecimal()
        or int(value.repository_id) < 1
        or value.url != f"https://github.com/OpenRSI-Foundation/{expected_name}"
        or type(value.created) is not bool
        or type(value.pushed) is not bool
        or type(value.team_access) is not bool
    ):
        raise OperationFailure("Publisher returned an invalid result")
    if not value.team_access:
        sys.stderr.write(
            "discussion-task: team all-crowdsourcing-write was not given write access to "
            f"{value.name}; grant the Publisher App organization Members read, request "
            "permission-members: read on the target repository token, and add the team by hand\n"
        )
    return value


def _read_reservation(
    path: object, expected_sha256: object
) -> RepositoryReservation:
    expected = _string(expected_sha256, "reservation digest")
    if _SHA256.fullmatch(expected) is None:
        raise InvalidInput("reservation digest was invalid")
    _, body = _read_bytes(path)
    if hashlib.sha256(body).hexdigest() != expected:
        raise InvalidInput("reservation digest did not match")
    try:
        value = _decode_json(body)
        reservation = RepositoryReservation.from_dict(value)
    except (TypeError, ValueError):
        raise InvalidInput("repository reservation was invalid") from None
    if body != _json_bytes(value):
        raise InvalidInput("repository reservation was not canonical")
    return reservation


def _reserve_publication(
    args: argparse.Namespace, runtime: Runtime
) -> dict[str, object]:
    state = _read_state(args.state)
    assert state is not None
    manifest = _manifest(args.manifest)
    _validate_local_manifest(manifest, state)
    token = _token(runtime, _PUBLISH_TOKEN_ENV)
    publisher = runtime.publisher(token, lambda *_: None)
    try:
        reservation = publisher.reserve(
            manifest.repository_root,
            manifest.slug,
            state,
            manifest=manifest,
        )
    except PublisherError:
        raise OperationFailure("repository reservation failed") from None
    body = _json_bytes(reservation.to_dict())
    changed = _atomic_write(args.reservation_out, body)
    return {
        "ok": True,
        "command": "reserve-publication",
        "changed": changed,
        "repository_name": reservation.repository_name,
        "reservation_sha256": hashlib.sha256(body).hexdigest(),
    }


def _apply_publication_reservation(
    args: argparse.Namespace, runtime: Runtime
) -> dict[str, object]:
    del runtime
    state = _read_state(args.state)
    assert state is not None
    reservation = _read_reservation(
        args.reservation, args.expected_reservation_sha256
    )
    try:
        updated = apply_publication_reservation(
            state,
            reservation,
            slug=args.slug,
            expected_publication_key=publication_key(
                state, args.slug, reservation.task_tree_sha256
            ),
        )
    except (TypeError, ValueError):
        raise InvalidInput("repository reservation did not match State") from None
    changed = _write_state(args.state, updated)
    return {
        "ok": True,
        "command": "apply-publication-reservation",
        "changed": changed,
        "replayed": not changed,
        "repository_name": reservation.repository_name,
    }


def _complete_publication(
    args: argparse.Namespace, runtime: Runtime
) -> dict[str, object]:
    state = _read_state(args.state)
    assert state is not None
    manifest = _manifest(args.manifest)
    reservation = _read_reservation(
        args.reservation, args.expected_reservation_sha256
    )
    if state.publication != Publication(
        reservation.repository_name,
        reservation.repository_id,
        reservation.repository_url,
        reservation.task_tree_sha256,
    ):
        raise InvalidInput("durable reservation did not match State")
    _validate_local_manifest(manifest, state)
    publisher = runtime.publisher(_token(runtime, _PUBLISH_TOKEN_ENV), lambda *_: None)
    try:
        result = publisher.complete(
            manifest.repository_root,
            manifest.slug,
            state,
            manifest=manifest,
        )
    except PublisherError:
        raise OperationFailure("publication completion failed") from None
    result = _published_result(result, state, manifest)
    return {
        "ok": True,
        "command": "complete-publication",
        "repository_name": result.name,
        "pushed": result.pushed,
        "replayed": not result.pushed,
        "team_access": result.team_access,
    }


def _finalize_publication(
    args: argparse.Namespace, runtime: Runtime
) -> dict[str, object]:
    del runtime
    state = _read_state(args.state)
    assert state is not None
    reservation = _read_reservation(
        args.reservation, args.expected_reservation_sha256
    )
    try:
        updated = finalize_publication(state, reservation, slug=args.slug)
    except (TypeError, ValueError):
        raise InvalidInput("publication could not be finalized") from None
    changed = _write_state(args.state, updated)
    return {
        "ok": True,
        "command": "finalize-publication",
        "changed": changed,
        "replayed": not changed,
        "repository_name": reservation.repository_name,
    }


def _publish(args: argparse.Namespace, runtime: Runtime) -> dict[str, object]:
    state = _read_state(args.state)
    assert state is not None
    manifest = _manifest(args.manifest)
    _validate_local_manifest(manifest, state)
    if _publication_matches(state, manifest):
        return {
            "ok": True,
            "command": "publish",
            "published": True,
            "replayed": True,
            "dry_run": bool(args.dry_run),
            "repository_name": state.publication.repository_name,
        }
    if (
        state.phase is not Phase.PUBLISHING
        or state.result not in {FinalStatus.PASS, FinalStatus.REVIEWED_WITH_FINAL_CORRECTIONS}
    ):
        raise InvalidInput("State was not publication eligible")
    if args.dry_run:
        return {
            "ok": True,
            "command": "publish",
            "published": False,
            "validated": True,
            "dry_run": True,
            "repository_name": repository_name(
                manifest.slug, state.source.discussion_number
            ),
        }
    token = _token(runtime, _PUBLISH_TOKEN_ENV)
    reserved_state = state

    def reserve(name: str, repository_id: str, url: str, tree_hash: str) -> None:
        nonlocal reserved_state
        expected_name = repository_name(manifest.slug, state.source.discussion_number)
        if (
            name != expected_name
            or not repository_id.isdecimal()
            or int(repository_id) < 1
            or url != f"https://github.com/OpenRSI-Foundation/{expected_name}"
            or tree_hash != manifest.task_tree_sha256
        ):
            raise InvalidInput("Publisher reservation was invalid")
        reserved_state = replace(
            state,
            publication=Publication(name, repository_id, url, tree_hash),
        )
        _write_state(args.state, reserved_state)

    publisher = runtime.publisher(token, reserve)
    try:
        raw_result = publisher.publish(
            manifest.repository_root,
            manifest.slug,
            state,
            manifest=manifest,
        )
    except PublisherError:
        raise OperationFailure("publication failed") from None
    except Exception:  # noqa: BLE001 - publisher boundary failures may hold private data.
        raise OperationFailure("publication boundary failed") from None
    result = _published_result(raw_result, state, manifest)
    final_state = replace(
        reserved_state,
        phase=Phase.PUBLISHED,
        publication=Publication(
            result.name,
            result.repository_id,
            result.url,
            manifest.task_tree_sha256,
        ),
    )
    _write_state(args.state, final_state)
    return {
        "ok": True,
        "command": "publish",
        "published": True,
        "created": result.created,
        "pushed": result.pushed,
        "team_access": result.team_access,
        "repository_name": result.name,
        "dry_run": False,
    }


def _reply_artifact(args: argparse.Namespace, state: TaskState, kind: str) -> str:
    if args.reply_artifact is None or args.expected_reply_artifact_sha256 is None:
        raise InvalidInput("reply artifact and digest were required")
    expected = _string(
        args.expected_reply_artifact_sha256,
        "reply artifact digest",
    )
    if _SHA256.fullmatch(expected) is None:
        raise InvalidInput("reply artifact digest was invalid")
    _, body = _read_bytes(args.reply_artifact)
    if hashlib.sha256(body).hexdigest() != expected:
        raise InvalidInput("reply artifact digest did not match")
    item = _exact(_decode_json(body), _REPLY_ARTIFACT_KEYS, "reply artifact")
    source_digest = _string(item["source_result_sha256"], "reply artifact source")
    if (
        type(item["schema"]) is not int
        or item["schema"] != 1
        or item["kind"] != kind
        or item["discussion_node_id"] != state.source.discussion_node_id
        or type(item["confirmation_version"]) is not int
        or item["confirmation_version"] != state.confirmation.version
        or _SHA256.fullmatch(source_digest) is None
    ):
        raise InvalidInput("reply artifact binding was invalid")
    text = _string(item["text"], "reply artifact text", allow_empty=kind == "stale-proposal")
    if kind == "stale-proposal":
        if text or state.phase is not Phase.STALE_PROPOSAL:
            raise InvalidInput("stale Proposal reply artifact was invalid")
        return ""
    if kind == "assumption-review":
        if (
            state.phase is not Phase.ASSUMPTIONS
            or state.result is not None
            or state.confirmation.sha256 is None
        ):
            raise InvalidInput("assumption reply artifact was stale")
    elif kind == "blocked":
        if state.result is not FinalStatus.BLOCKED or state.phase not in {
            Phase.ASSUMPTIONS,
            Phase.CONFIRMED,
        }:
            raise InvalidInput("blocked reply artifact was stale")
    elif kind == "internal-blocked" and (
        state.phase not in {Phase.ASSUMPTIONS, Phase.CONFIRMED}
        or state.result is not FinalStatus.BLOCKED
    ):
        raise InvalidInput("internal blocked reply artifact was stale")
    if kind in {"blocked", "internal-blocked"}:
        return validate_contributor_text(text)
    return validate_public_text(text)


def _without_reply_artifact(args: argparse.Namespace) -> None:
    if args.reply_artifact is not None or args.expected_reply_artifact_sha256 is not None:
        raise InvalidInput("reply kind does not accept an artifact")


def _reply_body(
    args: argparse.Namespace,
    state: TaskState,
    triggering_comment_node_id: str,
) -> tuple[str, str]:
    kind = args.kind
    node_id = state.source.discussion_node_id
    version = state.confirmation.version
    if kind != "progress" and args.progress is not None:
        raise InvalidInput("reply kind does not accept a progress phase")
    if args.agent_result is not None and (kind != "progress" or args.progress != "failed"):
        raise InvalidInput("Agent feedback requires failed progress")
    if kind == "accepted":
        _without_reply_artifact(args)
        initially_ready = state.phase is Phase.CONFIRMED and state.result is None
        later_success = (
            state.phase in {Phase.PUBLISHING, Phase.PUBLISHED}
            and state.result
            in {FinalStatus.PASS, FinalStatus.REVIEWED_WITH_FINAL_CORRECTIONS}
        )
        if not initially_ready and not later_success:
            raise InvalidInput("accepted reply was stale")
        return render_accepted(
            node_id,
            version,
            triggering_comment_node_id=triggering_comment_node_id,
            source_repository=_SOURCE_REPOSITORY,
        ), kind
    if kind == "assumption-review":
        return render_assumption_review(
            node_id,
            version,
            _reply_artifact(args, state, kind),
            triggering_comment_node_id=triggering_comment_node_id,
        ), kind
    if kind == "reconfirm-required":
        _without_reply_artifact(args)
        return render_reconfirm_required(
            node_id,
            version,
            triggering_comment_node_id=triggering_comment_node_id,
        ), kind
    if kind == "stale-proposal":
        _reply_artifact(args, state, kind)
        return render_stale_proposal(
            node_id,
            version,
            triggering_comment_node_id=triggering_comment_node_id,
            source_repository=_SOURCE_REPOSITORY,
        ), kind
    if kind == "blocked":
        return render_blocked(
            node_id,
            version,
            _reply_artifact(args, state, kind),
            triggering_comment_node_id=triggering_comment_node_id,
        ), kind
    if kind == "internal-blocked":
        return render_internal_blocked(
            node_id,
            version,
            _reply_artifact(args, state, kind),
            triggering_comment_node_id=triggering_comment_node_id,
        ), kind
    if kind == "progress":
        _without_reply_artifact(args)
        if args.progress is None:
            raise InvalidInput("progress reply requires a fixed phase")
        feedback = ""
        if args.agent_result is not None:
            try:
                _, result_body = _read_bytes(args.agent_result)
            except InvalidInput:
                pass  # Capture may have failed before any Agent report was frozen.
            else:
                feedback = agent_result_feedback(result_body)
        return render_progress(
            node_id,
            args.progress,
            triggering_comment_node_id=triggering_comment_node_id,
            agent_feedback=feedback,
            source_repository=_SOURCE_REPOSITORY,
        ), kind
    if kind == "status":
        _without_reply_artifact(args)
        if state.phase is Phase.PUBLISHED:
            summary = (
                f"A task repository already exists for this Discussion: {state.publication.repository_url}. "
                "Make revisions there, or submit a new Discussion to start fresh task generation. "
                "Editing this Discussion does not regenerate the existing task."
            )
        else:
            summary = f"Task phase is {state.phase.value}."
        if state.result is not None and state.phase is not Phase.PUBLISHED:
            summary += f" Result is {state.result.value}."
        return render_status(
            node_id,
            version,
            summary,
            triggering_comment_node_id=triggering_comment_node_id,
        ), kind
    if kind == "publication":
        _without_reply_artifact(args)
        if state.publication.repository_url is None:
            raise InvalidInput("publication reply was invalid")
        return render_publication(
            node_id,
            version,
            state.publication.repository_url,
            triggering_comment_node_id=triggering_comment_node_id,
            source_repository=_SOURCE_REPOSITORY,
        ), kind
    raise InvalidInput("reply kind was invalid")


def _reply_trigger(
    state: TaskState,
    comments: Sequence[DiscussionComment],
    viewer_login: str,
) -> DiscussionComment:
    approval = _observed_approval(state, comments, viewer_login)
    eligible = [
        comment
        for comment in comments
        if comment.node_id in state.processed_comment_ids
        and trigger_authority_kind(
            comment,
            approval,
            viewer_login,
            state.source.discussion_node_id,
            None,
        )
        is not None
    ]
    if not eligible:
        raise InvalidInput("reply lookup context had no authoritative trigger")
    return max(
        eligible,
        key=lambda comment: (
            max(comment.created_at, comment.updated_at),
            comment.node_id,
        ),
    )


def _validate_current_reply_authority(
    state: TaskState,
    kind: str,
    trigger: DiscussionComment,
    viewer: str,
    discussion: Discussion,
    comments: Sequence[DiscussionComment],
    authorized_actors: frozenset[tuple[str, int]],
) -> None:
    status_only = kind == "status" and state.phase is Phase.PUBLISHED
    trigger_approval = _observed_approval(state, comments, viewer) if status_only else state.proposal
    current_trigger = next(
        (comment for comment in comments if comment.node_id == trigger.node_id), None
    )
    expected_kind = (
        "proposal_pass"
        if trigger.node_id == trigger_approval.review_comment_id
        else "comment"
    )
    if (
        current_trigger is None
        or (
            current_trigger.body,
            current_trigger.author_login,
            current_trigger.author_id,
            current_trigger.created_at,
            current_trigger.updated_at,
        )
        != (
            trigger.body,
            trigger.author_login,
            trigger.author_id,
            trigger.created_at,
            trigger.updated_at,
        )
        or trigger_authority_kind(
            current_trigger,
            trigger_approval,
            viewer,
            discussion.node_id,
            authorized_actors,
        )
        != expected_kind
    ):
        raise AuthorizationFailure("reply trigger was no longer eligible")
    approval = select_current_approval(
        comments,
        viewer,
        discussion.title,
        discussion.body,
        discussion.node_id,
    )
    if kind == "stale-proposal":
        if state.phase is not Phase.STALE_PROPOSAL or (
            approval is not None and approval != state.proposal
        ):
            raise AuthorizationFailure("stale Proposal reply was no longer eligible")
    elif not status_only and approval != state.proposal:
        raise AuthorizationFailure("reply Proposal approval was no longer current")


def _post_reply(args: argparse.Namespace, runtime: Runtime) -> dict[str, object]:
    if args.kind == "progress":
        if (
            args.state is not None
            or args.comments is not None
            or args.preparation is None
            or args.expected_preparation_sha256 is None
        ):
            raise InvalidInput("progress reply requires one bound preparation")
        preparation = _read_preparation(
            args.preparation,
            args.expected_preparation_sha256,
        )
        state = preparation["candidate_state"]
        context_comments = preparation["comments"]
        trigger_id = preparation["dispatch"]["triggering_comment_node_id"]
        trigger = next(
            (comment for comment in context_comments if comment.node_id == trigger_id),
            None,
        )
        if trigger is None:
            raise InvalidInput("progress lookup context had no authoritative trigger")
    else:
        if (
            args.state is None
            or args.comments is None
            or args.preparation is not None
            or args.expected_preparation_sha256 is not None
        ):
            raise InvalidInput("reply requires State and comments")
        state = _read_state(args.state)
        assert state is not None
        context_comments = _read_comments_artifact(args.comments)
        try:
            reply_viewer = runtime.environment().get(_DISCUSSION_BOT_LOGIN_ENV)
        except Exception:  # noqa: BLE001 - custom environment mappings are untrusted.
            raise OperationFailure("environment could not be read") from None
        trigger = _reply_trigger(
            state,
            context_comments,
            _string(reply_viewer, "Discussion App bot login"),
        )
    body, kind = _reply_body(args, state, trigger.node_id)
    try:
        client, viewer = _discussion_client(runtime)
        dispatch = {
            "source_repository": state.source.repository,
            "discussion_number": state.source.discussion_number,
            "discussion_node_id": state.source.discussion_node_id,
            "triggering_comment_node_id": trigger.node_id,
        }
        discussion = _validate_discussion(
            client.fetch_discussion(
                state.source.discussion_number,
                expected_node_id=state.source.discussion_node_id,
            ),
            dispatch,
        )
        if not _state_source_matches(state, discussion):
            raise AuthorizationFailure("reply Discussion did not match State")
        fetched_comments = client.fetch_all_comments(
            discussion,
            triggering_node_id=trigger.node_id,
        )
        authorized_actors = _current_authorized_actors(
            discussion,
            client.fetch_organization_owners("OpenRSI-Foundation"),
        )
        if (
            state.phase is Phase.PUBLISHED
            and kind in {"accepted", "publication"}
            and select_current_approval(
                fetched_comments, viewer, discussion.title, discussion.body,
                discussion.node_id,
            ) != state.proposal
        ):
            # Publication remains pinned to its original proposal. An edited
            # proposal can request the existing repository's status, but must
            # not receive a renewed acceptance/publication announcement.
            status_args = argparse.Namespace(**{**vars(args), "kind": "status"})
            body, kind = _reply_body(status_args, state, trigger.node_id)
        reply_approval = (
            _observed_approval(state, fetched_comments, viewer)
            if kind == "status" else state.proposal
        )
        comments = _validate_comments(
            fetched_comments,
            discussion=discussion,
            trigger_id=trigger.node_id,
            authorized_actors=authorized_actors,
            trigger_kind=(
                "proposal_pass"
                if trigger.node_id == reply_approval.review_comment_id
                else "comment"
            ),
            approval=reply_approval,
            viewer_login=viewer,
        )
    except (InvalidInput, AuthorizationFailure):
        raise
    except Exception:  # noqa: BLE001 - network boundary failures are untrusted.
        raise OperationFailure("reply reconciliation failed") from None
    viewer = _string(viewer, "viewer login")
    _validate_current_reply_authority(
        state,
        kind,
        trigger,
        viewer,
        discussion,
        comments,
        authorized_actors,
    )
    replayed = any(comment.author_login == viewer and comment.body == body for comment in comments)
    if replayed or args.dry_run:
        return {
            "ok": True,
            "command": "post-reply",
            "kind": kind,
            "posted": False,
            "replayed": replayed,
            "dry_run": bool(args.dry_run),
        }
    try:
        reply_id = client.upsert_task_reply(
            state.source.discussion_node_id,
            comments,
            kind=kind,
            version=0 if kind == "progress" else state.confirmation.version,
            triggering_comment_node_id=trigger.node_id,
            body=body,
        )
    except Exception:  # noqa: BLE001 - network boundary failures are untrusted.
        raise OperationFailure("Discussion reply failed") from None
    if type(reply_id) is not str or _NODE_ID.fullmatch(reply_id) is None:
        raise OperationFailure("Discussion reply response was invalid")
    return {
        "ok": True,
        "command": "post-reply",
        "kind": kind,
        "posted": True,
        "replayed": False,
        "dry_run": False,
    }


def _post_failure(args: argparse.Namespace, runtime: Runtime) -> dict[str, object]:
    environment = runtime.environment()
    dispatch = _dispatch(
        _read_json(args.dispatch) if args.dispatch else
        _decode_json(_string(environment.get("RSI_FAILURE_DISPATCH_JSON"), "failure dispatch").encode())
    )
    client, viewer = _discussion_client(runtime)
    discussion = _validate_discussion(
        client.fetch_discussion(dispatch["discussion_number"], expected_node_id=dispatch["discussion_node_id"]),
        dispatch,
    )
    comments = client.fetch_all_comments(discussion, triggering_node_id=dispatch["triggering_comment_node_id"])
    actors = _current_authorized_actors(discussion, client.fetch_organization_owners("OpenRSI-Foundation"))
    approval = select_current_approval(comments, viewer, discussion.title, discussion.body, discussion.node_id)
    trigger = next((item for item in comments if item.node_id == dispatch["triggering_comment_node_id"]), None)
    if trigger is None or (
        dispatch["trigger_kind"] == "proposal_pass" and (
            approval is None or not is_automatic_pass_authority(trigger, approval, viewer, discussion.node_id)
        )
    ) or (
        dispatch["trigger_kind"] == "comment" and (
            (trigger.author_login, trigger.author_id) not in actors
            or trigger.updated_at != trigger.created_at
            or parse_task_command(trigger.body) is None
        )
    ):
        raise AuthorizationFailure("failure reply trigger was no longer eligible")
    details = "Failed step: " + _string(args.failed_step, "failed step") + "."
    if args.workflow_error is not None and Path(args.workflow_error).is_file():
        error = _read_json(args.workflow_error)
        details += "\n\n" + _string(error.get("details"), "workflow diagnostic")
    repository = environment.get("GITHUB_REPOSITORY", "")
    run_id = environment.get("GITHUB_RUN_ID", "")
    if repository in {_SOURCE_REPOSITORY, _SKILLS_REPOSITORY} and re.fullmatch(r"[1-9][0-9]*", run_id):
        details += f"\n\n[Workflow run](https://github.com/{repository}/actions/runs/{run_id})"
    feedback = ""
    if args.agent_result is not None and Path(args.agent_result).is_file():
        report_path, report = _read_bytes(args.agent_result)
        feedback = agent_result_feedback(report, full_report=True)
        # Workflow Python parsers run outside cli.main. Show their diagnostic
        # alongside, never instead of, the complete frozen Agent feedback.
        try:
            if report_path.name == "assumptions-result.json":
                parse_assumptions_result(report)
            elif report_path.name in {"generation-zero.json", "generation-one.json", "generation-two.json"}:
                count = {"generation-zero.json": 0, "generation-one.json": 1, "generation-two.json": 2}[report_path.name]
                parse_generation_result(report, expected_correction_count=count, allow_incomplete_validation=True)
            elif report_path.name in {"initial-review.json", "rereview.json"}:
                parse_review_result(report)
        except AgentInvocationFailure:
            details += "\n\nOperational failure reported by the Agent; no contributor decision is requested. See the evidence and handoff below."
        except AgentResultError as error:
            details += f"\n\nStructured Agent report error: {error}."
    body = render_progress(discussion.node_id, "failed", triggering_comment_node_id=trigger.node_id,
                           workflow_feedback=details, agent_feedback=feedback,
                           source_repository=_SOURCE_REPOSITORY)
    replayed = any(item.author_login == viewer and item.body == body for item in comments)
    if not replayed and not args.dry_run:
        client.upsert_task_reply(discussion.node_id, comments, kind="progress", version=0,
                                triggering_comment_node_id=trigger.node_id, body=body)
    return {"ok": True, "command": "post-failure", "posted": not replayed and not args.dry_run,
            "replayed": replayed, "dry_run": bool(args.dry_run)}


def _reset(args: argparse.Namespace, runtime: Runtime) -> dict[str, object]:
    dispatch = _dispatch(_read_json(args.dispatch))
    try:
        client, _viewer = _discussion_client(runtime)
        discussion = _validate_discussion(
            client.fetch_discussion(
                dispatch["discussion_number"],
                expected_node_id=dispatch["discussion_node_id"],
            ),
            dispatch,
        )
        owners = client.fetch_organization_owners("OpenRSI-Foundation")
        authorized_actors = _current_authorized_actors(discussion, owners)
        comments = _validate_comments(
            client.fetch_all_comments(
                discussion,
                triggering_node_id=dispatch["triggering_comment_node_id"],
            ),
            discussion=discussion,
            trigger_id=dispatch["triggering_comment_node_id"],
            authorized_actors=authorized_actors,
        )
        validate_reset_trigger(
            comments,
            triggering_comment_node_id=dispatch["triggering_comment_node_id"],
            authorized_actors=authorized_actors,
        )
    except AuthorizationFailure:
        raise
    except ValueError:
        raise AuthorizationFailure("reset command was not eligible") from None
    except Exception:  # noqa: BLE001 - GitHub responses may contain private data.
        raise OperationFailure("reset preflight failed") from None

    state_root = _explicit_path(args.state_root)
    if not state_root.is_dir():
        raise InvalidInput("State root was not a directory")
    state_token = _token(runtime, _STATE_WRITE_TOKEN_ENV)
    try:
        state_repository = runtime.state_repository(state_root, state_token)
        state_snapshot = state_repository.read_remote_state(
            dispatch["discussion_number"]
        )
    except StateGitError:
        raise OperationFailure("State reset failed") from None
    except OperationFailure:
        raise
    except Exception:  # noqa: BLE001 - State failures may contain credentials.
        raise OperationFailure("State reset failed") from None

    if state_snapshot is not None:
        try:
            state = TaskState.from_dict(_decode_json(state_snapshot.body))
        except (InvalidInput, TypeError, ValueError):
            raise OperationFailure("State reset failed") from None
        if not _state_source_matches(state, discussion):
            raise AuthorizationFailure("State source did not match Discussion")

    if state_snapshot is not None and state.phase is Phase.PUBLISHED:
        body = render_reset_denied(
            state.source.discussion_node_id,
            state.confirmation.version,
            triggering_comment_node_id=dispatch["triggering_comment_node_id"],
        )
        try:
            client.upsert_task_reply(
                state.source.discussion_node_id,
                comments,
                kind="reset-denied",
                version=state.confirmation.version,
                triggering_comment_node_id=dispatch["triggering_comment_node_id"],
                body=body,
            )
        except Exception:  # noqa: BLE001 - GitHub responses may contain private data.
            raise OperationFailure("reset denial reply failed") from None
        return {
            "ok": True,
            "command": "reset",
            "reset": False,
            "reason": "published",
        }

    try:
        state_branch_deleted = state_repository.delete_remote_branch(
            dispatch["discussion_number"],
            expected_head=(
                None if state_snapshot is None else state_snapshot.commit
            ),
        )
    except StateGitError:
        raise OperationFailure("State reset failed") from None
    except OperationFailure:
        raise
    except Exception:  # noqa: BLE001 - State failures may contain credentials.
        raise OperationFailure("State reset failed") from None

    body = render_reset_complete(
        discussion.node_id,
        0,
        triggering_comment_node_id=dispatch["triggering_comment_node_id"],
    )
    try:
        reply_id = client.upsert_task_reply(
            discussion.node_id,
            comments,
            kind="reset-complete",
            version=0,
            triggering_comment_node_id=dispatch["triggering_comment_node_id"],
            body=body,
        )
    except Exception:  # noqa: BLE001 - GitHub responses may contain comment data.
        raise OperationFailure("reset completion reply failed") from None
    if type(reply_id) is not str or _NODE_ID.fullmatch(reply_id) is None:
        raise OperationFailure("reset completion reply response was invalid")
    return {
        "ok": True,
        "command": "reset",
        "state_branch_deleted": bool(state_branch_deleted),
        "comments_deleted": 0,
        "reply_posted": True,
    }


def _execute(args: argparse.Namespace, runtime: Runtime) -> dict[str, object]:
    handlers: dict[str, Callable[[argparse.Namespace, Runtime], dict[str, object]]] = {
        "post-failure": _post_failure,
        "prepare": _prepare,
        "apply-assumptions": _apply_assumptions,
        "bind-confirmation": _bind_confirmation,
        "apply-generation": _apply_generation,
        "build-blocked-reply": _build_blocked_reply,
        "assemble-publication": _assemble_publication,
        "build-publication-binding": _build_publication_binding,
        "inspect-publication": _inspect_publication,
        "publication-preflight": _publication_preflight,
        "invalidate-publication": _invalidate_publication,
        "reserve-publication": _reserve_publication,
        "apply-publication-reservation": _apply_publication_reservation,
        "complete-publication": _complete_publication,
        "finalize-publication": _finalize_publication,
        "publish": _publish,
        "post-reply": _post_reply,
        "reset": _reset,
    }
    return handlers[args.command](args, runtime)


def _emit(value: Mapping[str, object]) -> None:
    sys.stdout.write(
        json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        + "\n"
    )


def _fail(code: int, error: str, diagnostic: str) -> int:
    _emit({"ok": False, "error": error})
    sys.stderr.write(f"discussion-task: {diagnostic}\n")
    return code


def _find_retryable(error: BaseException) -> GitHubTransientError | None:
    # Domain wrappers intentionally suppress raw network causes in public logs.
    # Walk their exception context without printing it, retaining only our typed
    # credential-free recovery signal.
    current: BaseException | None = error
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, GitHubTransientError):
            return current
        current = current.__cause__ or current.__context__
    return None


def _operation_failed(error: BaseException) -> int:
    transient = _find_retryable(error)
    if transient is not None:
        emit_retry_diagnostic(transient)
        return _fail(75, "github-retryable", "GitHub operation temporarily unavailable")
    current: BaseException | None = error
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, PublicationOperationError):
            diagnostic = {
                "schema": 1, "operation": current.operation,
                "status": current.status, "returncode": current.returncode,
            }
            sys.stderr.write("RSI_PUBLICATION_FAILURE " + json.dumps(diagnostic, sort_keys=True) + "\n")
            break
        current = current.__cause__ or current.__context__
    return _fail(5, "operation-failed", "operation failed")


def _record_workflow_error(args: argparse.Namespace, runtime: Runtime, error: BaseException) -> None:
    """Keep controller diagnostics even when prepare could not complete."""
    try:
        root = runtime.environment().get("RSI_CONTROLLER_ROOT")
        if root and args.command != "post-failure":
            details = str(error) if isinstance(error, (
                InvalidInput, AuthorizationFailure, AgentResultError, GeneratedTreeError,
                PublicReplyError, OperationFailure, PublisherError,
            )) else type(error).__name__
            if isinstance(error, PublicationOperationError):
                details += f" (operation={error.operation}, HTTP={error.status}, exit={error.returncode})"
            Path(root).mkdir(parents=True, exist_ok=True)
            _atomic_write(str(Path(root) / "workflow-error.json"), _json_bytes({
                "command": args.command, "details": details,
            }))
    except Exception:  # Diagnostics must never replace the original failure.
        pass


def main(argv: Sequence[str] | None = None, *, runtime: Runtime | None = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(None if argv is None else list(argv))
    except CLIUsageError:
        return _fail(2, "usage", "invalid arguments")
    current_runtime = Runtime() if runtime is None else runtime
    if type(current_runtime) is not Runtime:
        return _fail(5, "operation-failed", "operation failed")
    try:
        result = _execute(args, current_runtime)
    except AuthorizationFailure as error:
        _record_workflow_error(args, current_runtime, error)
        return _fail(4, "authorization-failed", "authorization failed")
    except (
        InvalidInput,
        AgentResultError,
        GeneratedTreeError,
        PublicReplyError,
        TypeError,
        ValueError,
    ) as error:
        _record_workflow_error(args, current_runtime, error)
        return _fail(3, "invalid-input", "invalid input")
    except (OperationFailure, PublisherError) as error:
        _record_workflow_error(args, current_runtime, error)
        return _operation_failed(error)
    except Exception as error:  # noqa: BLE001 - final failure boundary.
        _record_workflow_error(args, current_runtime, error)
        return _operation_failed(error)
    _emit(result)
    return 0


__all__ = ["Runtime", "build_parser", "main"]
