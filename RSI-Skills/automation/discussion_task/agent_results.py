from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from pathlib import PurePosixPath
from typing import Any

from .models import (
    AUTOMATIC_FLOW_BASE_SKILLS_COMMIT,
    FinalStatus,
    Phase,
    TaskState,
)

MAX_RESULT_BYTES = 2_000_000
MAX_MARKDOWN_CHARS = 200_000
MAX_TEXT_CHARS = 20_000
MAX_ITEMS = 1_000
MAX_SLUG_CHARS = 63


class AgentResultError(ValueError):
    """A structured agent result did not satisfy its trusted contract."""


class AgentInvocationFailure(AgentResultError):
    """An operational failure, never a contributor decision or READY result."""


class AssumptionsStatus(str, Enum):
    READY = "READY"
    BLOCKED = "BLOCKED"
    FAILED = "FAILED"


class GenerationStatus(str, Enum):
    READY = "READY"
    BLOCKED = "BLOCKED"


class BlockerKind(str, Enum):
    NONE = "NONE"
    CONTRIBUTOR_INPUT = "CONTRIBUTOR_INPUT"
    INTERNAL = "INTERNAL"


class ContractArea(str, Enum):
    NONE = "NONE"
    RESEARCH_QUESTION = "RESEARCH_QUESTION"
    BASELINE = "BASELINE"
    EVALUATION_REWARD = "EVALUATION_REWARD"
    ACTION_SPACE = "ACTION_SPACE"
    DATA_BOUNDARY = "DATA_BOUNDARY"
    NETWORK_BOUNDARY = "NETWORK_BOUNDARY"
    COMPUTE_CONTRACT = "COMPUTE_CONTRACT"


class DecisionCategory(str, Enum):
    NONE = "NONE"
    CONTRIBUTOR_RESEARCH_QUESTION = "CONTRIBUTOR_RESEARCH_QUESTION"
    CONTRIBUTOR_BASELINE = "CONTRIBUTOR_BASELINE"
    CONTRIBUTOR_EVALUATION_REWARD = "CONTRIBUTOR_EVALUATION_REWARD"
    CONTRIBUTOR_ACTION_SPACE = "CONTRIBUTOR_ACTION_SPACE"
    CONTRIBUTOR_DATA_BOUNDARY = "CONTRIBUTOR_DATA_BOUNDARY"
    CONTRIBUTOR_NETWORK_BOUNDARY = "CONTRIBUTOR_NETWORK_BOUNDARY"
    CONTRIBUTOR_COMPUTE_CONTRACT = "CONTRIBUTOR_COMPUTE_CONTRACT"
    IMPLEMENTATION_BACKEND = "IMPLEMENTATION_BACKEND"
    IMPLEMENTATION_DEPENDENCY = "IMPLEMENTATION_DEPENDENCY"
    IMPLEMENTATION_TRANSPORT = "IMPLEMENTATION_TRANSPORT"
    IMPLEMENTATION_PACKAGING = "IMPLEMENTATION_PACKAGING"
    IMPLEMENTATION_RUNNER_AGGREGATION = "IMPLEMENTATION_RUNNER_AGGREGATION"
    IMPLEMENTATION_PERMISSIONS = "IMPLEMENTATION_PERMISSIONS"
    IMPLEMENTATION_VALIDATOR_ENVIRONMENT_TOOLING = (
        "IMPLEMENTATION_VALIDATOR_ENVIRONMENT_TOOLING"
    )
    IMPLEMENTATION_TIMEOUT = "IMPLEMENTATION_TIMEOUT"
    IMPLEMENTATION_WORKFLOW = "IMPLEMENTATION_WORKFLOW"


_CONTRIBUTOR_DECISION_AREAS = {
    DecisionCategory.CONTRIBUTOR_RESEARCH_QUESTION: ContractArea.RESEARCH_QUESTION,
    DecisionCategory.CONTRIBUTOR_BASELINE: ContractArea.BASELINE,
    DecisionCategory.CONTRIBUTOR_EVALUATION_REWARD: ContractArea.EVALUATION_REWARD,
    DecisionCategory.CONTRIBUTOR_ACTION_SPACE: ContractArea.ACTION_SPACE,
    DecisionCategory.CONTRIBUTOR_DATA_BOUNDARY: ContractArea.DATA_BOUNDARY,
    DecisionCategory.CONTRIBUTOR_NETWORK_BOUNDARY: ContractArea.NETWORK_BOUNDARY,
    DecisionCategory.CONTRIBUTOR_COMPUTE_CONTRACT: ContractArea.COMPUTE_CONTRACT,
}
_IMPLEMENTATION_DECISION_CATEGORIES = frozenset(DecisionCategory) - {
    DecisionCategory.NONE,
    *_CONTRIBUTOR_DECISION_AREAS,
}


class ReviewPass(str, Enum):
    INITIAL = "INITIAL"
    RE_REVIEW = "RE-REVIEW"


class ReviewDecision(str, Enum):
    PASS = "PASS"
    CHANGES_REQUIRED = "CHANGES_REQUIRED"
    BLOCKED = "BLOCKED"


class FindingSeverity(str, Enum):
    BLOCKER = "BLOCKER"
    MAJOR = "MAJOR"
    MINOR = "MINOR"


class ValidationOutcome(str, Enum):
    PASS = "PASS"
    FAIL = "FAIL"
    NOT_RUN = "NOT_RUN"


class WarningDispositionKind(str, Enum):
    FIXED = "FIXED"
    ACCEPTED = "ACCEPTED"
    BLOCKED = "BLOCKED"


@dataclass(frozen=True)
class AssumptionsResult:
    mode: str
    status: AssumptionsStatus
    confirmation_markdown: str
    evidence_markdown: str
    assumptions_markdown: str
    handoff_markdown: str
    blockers: tuple[str, ...]
    blocker_kind: BlockerKind
    decision_category: DecisionCategory
    contract_area: ContractArea
    blocker_basis: BlockerBasis
    public_blocker: str
    task_files_written: bool


@dataclass(frozen=True)
class ValidationResult:
    command: str
    outcome: ValidationOutcome
    details: str


@dataclass(frozen=True)
class WarningDisposition:
    warning: str
    disposition: WarningDispositionKind
    evidence: str


@dataclass(frozen=True)
class GenerationResult:
    slug: str
    status: GenerationStatus
    blocker_kind: BlockerKind
    decision_category: DecisionCategory
    contract_area: ContractArea
    blocker_basis: BlockerBasis
    public_blocker: str
    summary: str
    validation_commands: tuple[str, ...]
    validation_results: tuple[ValidationResult, ...]
    warning_dispositions: tuple[WarningDisposition, ...]
    correction_count: int
    changed_paths: tuple[str, ...]


@dataclass(frozen=True)
class ReviewFinding:
    severity: FindingSeverity
    evidence: str
    requirement: str
    required_correction: str


@dataclass(frozen=True)
class ReviewResult:
    review_pass: ReviewPass
    decision: ReviewDecision
    blocker_kind: BlockerKind
    decision_category: DecisionCategory
    contract_area: ContractArea
    blocker_basis: BlockerBasis
    public_blocker: str
    findings: tuple[ReviewFinding, ...]
    checks_rerun: tuple[str, ...]
    residual_risks: tuple[str, ...]


@dataclass(frozen=True)
class BlockerBasis:
    proposal_gap_or_contradiction: str
    official_evidence_gap: str
    material_resolutions: tuple[str, ...]
    no_default_reason: str
    public_question: str
    decision_impact: str


def render_contributor_blocker(basis: BlockerBasis) -> str:
    return f"{basis.public_question}\n\nImpact: {basis.decision_impact}"


_ASSUMPTIONS_KEYS = frozenset(
    {
        "mode",
        "status",
        "confirmation_markdown",
        "evidence_markdown",
        "assumptions_markdown",
        "handoff_markdown",
        "blockers",
        "blocker_kind",
        "decision_category",
        "contract_area",
        "blocker_basis",
        "public_blocker",
        "task_files_written",
    }
)
_GENERATION_KEYS = frozenset(
    {
        "slug",
        "status",
        "blocker_kind",
        "decision_category",
        "contract_area",
        "blocker_basis",
        "public_blocker",
        "summary",
        "validation_commands",
        "validation_results",
        "warning_dispositions",
        "correction_count",
        "changed_paths",
    }
)
_REVIEW_KEYS = frozenset(
    {
        "review_pass",
        "decision",
        "blocker_kind",
        "decision_category",
        "contract_area",
        "blocker_basis",
        "public_blocker",
        "findings",
        "checks_rerun",
        "residual_risks",
    }
)
_VALIDATION_RESULT_KEYS = frozenset({"command", "outcome", "details"})
_WARNING_KEYS = frozenset({"warning", "disposition", "evidence"})
_FINDING_KEYS = frozenset(
    {"severity", "evidence", "requirement", "required_correction"}
)
_BLOCKER_BASIS_KEYS = frozenset(
    {
        "proposal_gap_or_contradiction",
        "official_evidence_gap",
        "material_resolutions",
        "no_default_reason",
        "public_question",
        "decision_impact",
    }
)
_SLUG = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*\Z")
class _DuplicateKey(ValueError):
    pass


def _object_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise _DuplicateKey
        result[key] = value
    return result


def _reject_constant(_: str) -> None:
    raise ValueError


def _decode_object(value: object, contract: str) -> dict[str, Any]:
    if isinstance(value, Mapping):
        try:
            result = dict(value)
        except Exception:  # noqa: BLE001 - custom mappings are untrusted input.
            raise AgentResultError(f"invalid {contract} result object") from None
    elif type(value) is str or type(value) is bytes:
        try:
            if type(value) is bytes:
                if len(value) > MAX_RESULT_BYTES:
                    raise ValueError
                text = value.decode("utf-8")
            else:
                encoded = value.encode("utf-8")
                if len(encoded) > MAX_RESULT_BYTES:
                    raise ValueError
                text = value
            result = json.loads(
                text,
                object_pairs_hook=_object_pairs,
                parse_constant=_reject_constant,
            )
        except (TypeError, ValueError, UnicodeError):
            raise AgentResultError(f"invalid {contract} result JSON") from None
    else:
        raise AgentResultError(f"invalid {contract} result type")
    if type(result) is not dict:
        raise AgentResultError(f"invalid {contract} result object")
    return result


def _exact_object(value: object, keys: frozenset[str], field: str) -> dict[str, Any]:
    if type(value) is not dict or set(value) != keys:
        raise AgentResultError(f"invalid {field} object")
    return value


def _text(
    value: object,
    field: str,
    *,
    maximum: int = MAX_TEXT_CHARS,
    allow_empty: bool = False,
    allow_newlines: bool = True,
) -> str:
    if type(value) is not str:
        raise AgentResultError(f"invalid {field} string")
    try:
        value.encode("utf-8")
    except UnicodeError:
        raise AgentResultError(f"invalid {field} string") from None
    if len(value) > maximum or (not allow_empty and not value.strip()):
        raise AgentResultError(f"invalid {field} string")
    if any(
        (ord(character) < 32 or 127 <= ord(character) <= 159)
        and character not in "\t\r\n"
        for character in value
    ):
        raise AgentResultError(f"invalid {field} string")
    if not allow_newlines and ("\n" in value or "\r" in value):
        raise AgentResultError(f"invalid {field} string")
    return value


def _bool(value: object, field: str) -> bool:
    if type(value) is not bool:
        raise AgentResultError(f"invalid {field} boolean")
    return value


def _bounded_int(value: object, field: str, minimum: int, maximum: int) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise AgentResultError(f"invalid {field} integer")
    return value


def _list(value: object, field: str, *, allow_empty: bool = True) -> list[Any]:
    if type(value) is not list or len(value) > MAX_ITEMS or (not allow_empty and not value):
        raise AgentResultError(f"invalid {field} array")
    return value


def _enum(enum_type: type[Enum], value: object, field: str) -> Any:
    if type(value) is not str:
        raise AgentResultError(f"invalid {field} value")
    try:
        return enum_type(value)
    except ValueError:
        raise AgentResultError(f"invalid {field} value") from None


def _unique(values: tuple[str, ...], field: str) -> None:
    if len(values) != len(set(values)):
        raise AgentResultError(f"duplicate {field} values")


def _empty_blocker_basis() -> BlockerBasis:
    return BlockerBasis("", "", (), "", "", "")


def _parse_blocker_contract(
    payload: dict[str, Any], contract: str
) -> tuple[BlockerKind, DecisionCategory, ContractArea, BlockerBasis, str]:
    blocker_kind = _enum(BlockerKind, payload["blocker_kind"], f"{contract} blocker kind")
    decision_category = _enum(
        DecisionCategory,
        payload["decision_category"],
        f"{contract} decision category",
    )
    contract_area = _enum(ContractArea, payload["contract_area"], f"{contract} contract area")
    raw_basis = _exact_object(payload["blocker_basis"], _BLOCKER_BASIS_KEYS, "blocker basis")
    basis = BlockerBasis(
        proposal_gap_or_contradiction=_text(
            raw_basis["proposal_gap_or_contradiction"],
            "proposal gap or contradiction",
            allow_empty=True,
        ),
        official_evidence_gap=_text(
            raw_basis["official_evidence_gap"],
            "official evidence gap",
            allow_empty=True,
        ),
        material_resolutions=tuple(
            _text(item, "material resolution", allow_empty=True)
            for item in _list(raw_basis["material_resolutions"], "material_resolutions")
        ),
        no_default_reason=_text(
            raw_basis["no_default_reason"], "no default reason", allow_empty=True
        ),
        public_question=_text(
            raw_basis["public_question"], "public question", allow_empty=True
        ),
        decision_impact=_text(
            raw_basis["decision_impact"], "decision impact", allow_empty=True
        ),
    )
    public_blocker = _text(
        payload["public_blocker"],
        f"{contract} public blocker",
        maximum=MAX_MARKDOWN_CHARS,
        allow_empty=True,
    )
    if blocker_kind is not BlockerKind.CONTRIBUTOR_INPUT:
        if contract_area is not ContractArea.NONE or basis != _empty_blocker_basis():
            raise AgentResultError(f"inconsistent {contract} non-contributor blocker")
        if (
            blocker_kind is BlockerKind.NONE
            and decision_category is not DecisionCategory.NONE
        ) or (
            blocker_kind is BlockerKind.INTERNAL
            and decision_category not in _IMPLEMENTATION_DECISION_CATEGORIES
        ):
            raise AgentResultError(f"inconsistent {contract} decision category")
        return blocker_kind, decision_category, contract_area, basis, public_blocker

    expected_area = _CONTRIBUTOR_DECISION_AREAS.get(decision_category)
    if expected_area is None or contract_area is not expected_area:
        raise AgentResultError(f"invalid contributor {contract} decision category")
    if not all(
        (
            basis.proposal_gap_or_contradiction.strip(),
            basis.official_evidence_gap.strip(),
            basis.no_default_reason.strip(),
            basis.public_question.strip(),
            basis.decision_impact.strip(),
        )
    ):
        raise AgentResultError(f"incomplete contributor {contract} basis")
    if not 2 <= len(basis.material_resolutions) <= 3 or any(
        not resolution.strip() for resolution in basis.material_resolutions
    ):
        raise AgentResultError(f"invalid contributor {contract} resolutions")
    _unique(basis.material_resolutions, "material resolution")
    if basis.public_question.count("?") != 1:
        raise AgentResultError(f"invalid contributor {contract} question")
    if public_blocker != render_contributor_blocker(basis):
        raise AgentResultError(f"mismatched contributor {contract} blocker")
    return blocker_kind, decision_category, contract_area, basis, public_blocker


def parse_assumptions_result(value: object) -> AssumptionsResult:
    payload = _exact_object(
        _decode_object(value, "assumptions"), _ASSUMPTIONS_KEYS, "assumptions"
    )
    if payload["mode"] != "ASSUMPTION_REVIEW":
        raise AgentResultError("invalid assumptions mode")
    status = _enum(AssumptionsStatus, payload["status"], "assumptions status")
    confirmation = _text(
        payload["confirmation_markdown"],
        "confirmation_markdown",
        maximum=MAX_MARKDOWN_CHARS,
        allow_empty=True,
    )
    evidence = _text(
        payload["evidence_markdown"], "evidence_markdown", maximum=MAX_MARKDOWN_CHARS
    )
    assumptions = _text(
        payload["assumptions_markdown"],
        "assumptions_markdown",
        maximum=MAX_MARKDOWN_CHARS,
    )
    handoff = _text(
        payload["handoff_markdown"],
        "handoff_markdown",
        maximum=MAX_MARKDOWN_CHARS,
    )
    blockers = tuple(
        _text(item, "blocker") for item in _list(payload["blockers"], "blockers")
    )
    _unique(blockers, "blocker")
    (
        blocker_kind,
        decision_category,
        contract_area,
        blocker_basis,
        public_blocker,
    ) = _parse_blocker_contract(payload, "assumptions")
    if blocker_kind is BlockerKind.INTERNAL:
        raise AgentResultError(
            "agent-owned failures may not terminate assumption review"
        )
    task_files_written = _bool(payload["task_files_written"], "task_files_written")

    if task_files_written:
        raise AgentResultError("Stages 1-6 may not report task file writes")
    if status is AssumptionsStatus.FAILED:
        if confirmation or blockers or blocker_kind is not BlockerKind.NONE or public_blocker:
            raise AgentResultError("inconsistent FAILED assumptions result")
        raise AgentInvocationFailure("assumption invocation failed; see Agent evidence and handoff")
    if status is AssumptionsStatus.READY:
        if (
            not confirmation.strip()
            or blockers
            or blocker_kind is not BlockerKind.NONE
            or public_blocker
        ):
            raise AgentResultError("inconsistent READY assumptions result")
    elif (
        confirmation
        or len(blockers) != 1
        or blocker_kind is BlockerKind.NONE
        or blockers != (public_blocker,)
        or not public_blocker.strip()
    ):
        raise AgentResultError("inconsistent BLOCKED assumptions result")

    return AssumptionsResult(
        mode="ASSUMPTION_REVIEW",
        status=status,
        confirmation_markdown=confirmation,
        evidence_markdown=evidence,
        assumptions_markdown=assumptions,
        handoff_markdown=handoff,
        blockers=blockers,
        blocker_kind=blocker_kind,
        decision_category=decision_category,
        contract_area=contract_area,
        blocker_basis=blocker_basis,
        public_blocker=public_blocker,
        task_files_written=False,
    )


def _parse_changed_path(value: object, slug: str) -> str:
    path = _text(value, "changed path", allow_newlines=False)
    if (
        path != path.strip()
        or any(
            ord(character) < 32 or 127 <= ord(character) <= 159
            for character in path
        )
        or "\\" in path
        or "//" in path
        or path.startswith("/")
    ):
        raise AgentResultError("invalid changed path")
    parts = path.split("/")
    if len(parts) < 2 or parts[0] != slug or any(part in {"", ".", ".."} for part in parts):
        raise AgentResultError("invalid changed path")
    pure = PurePosixPath(path)
    if pure.is_absolute() or pure.as_posix() != path:
        raise AgentResultError("invalid changed path")
    return path


def parse_generation_result(
    value: object,
    *,
    expected_correction_count: int | None = None,
    allow_incomplete_validation: bool = False,
) -> GenerationResult:
    """Parse a report; only intermediate review may accept unfinished checks.

    Final application, attestation, and publication recovery use the strict
    default. Intermediate parsing preserves every failure for review/correction.
    """
    payload = _exact_object(
        _decode_object(value, "generation"), _GENERATION_KEYS, "generation"
    )
    slug = _text(payload["slug"], "slug", maximum=MAX_SLUG_CHARS, allow_newlines=False)
    if not _SLUG.fullmatch(slug):
        raise AgentResultError("invalid slug")
    status = _enum(GenerationStatus, payload["status"], "generation status")
    (
        blocker_kind,
        decision_category,
        contract_area,
        blocker_basis,
        public_blocker,
    ) = _parse_blocker_contract(payload, "generation")
    if blocker_kind is BlockerKind.INTERNAL:
        raise AgentResultError(
            "agent-owned implementation failures may not terminate generation"
        )
    summary = _text(payload["summary"], "summary", allow_newlines=False)
    correction_count = _bounded_int(payload["correction_count"], "correction_count", 0, 2)
    if expected_correction_count is not None:
        expected = _bounded_int(
            expected_correction_count, "expected_correction_count", 0, 2
        )
        if correction_count != expected:
            raise AgentResultError("generation correction round mismatch")

    validation_commands = tuple(
        _text(item, "validation command", allow_newlines=False)
        for item in _list(
            payload["validation_commands"], "validation_commands", allow_empty=False
        )
    )
    _unique(validation_commands, "validation command")

    validation_results: list[ValidationResult] = []
    for item in _list(
        payload["validation_results"], "validation_results", allow_empty=False
    ):
        result = _exact_object(item, _VALIDATION_RESULT_KEYS, "validation result")
        validation_results.append(
            ValidationResult(
                command=_text(result["command"], "validation result command", allow_newlines=False),
                outcome=_enum(
                    ValidationOutcome, result["outcome"], "validation result outcome"
                ),
                details=_text(result["details"], "validation result details"),
            )
        )
    if tuple(result.command for result in validation_results) != validation_commands:
        raise AgentResultError("validation commands and results do not match")

    warning_dispositions: list[WarningDisposition] = []
    for item in _list(payload["warning_dispositions"], "warning_dispositions"):
        warning = _exact_object(item, _WARNING_KEYS, "warning disposition")
        warning_dispositions.append(
            WarningDisposition(
                warning=_text(warning["warning"], "warning"),
                disposition=_enum(
                    WarningDispositionKind,
                    warning["disposition"],
                    "warning disposition",
                ),
                evidence=_text(warning["evidence"], "warning evidence"),
            )
        )

    changed_paths = tuple(
        _parse_changed_path(item, slug)
        for item in _list(payload["changed_paths"], "changed_paths")
    )
    _unique(changed_paths, "changed path")

    incomplete = any(
        result.outcome is not ValidationOutcome.PASS for result in validation_results
    ) or any(
        warning.disposition is WarningDispositionKind.BLOCKED
        for warning in warning_dispositions
    )
    if status is GenerationStatus.READY and (
        (incomplete and not allow_incomplete_validation) or not changed_paths
    ):
        raise AgentResultError("inconsistent READY generation result")
    if status is GenerationStatus.READY:
        if blocker_kind is not BlockerKind.NONE or public_blocker:
            raise AgentResultError("inconsistent READY generation blocker")
    elif blocker_kind is BlockerKind.NONE:
        raise AgentResultError("inconsistent BLOCKED generation blocker")
    elif not public_blocker.strip():
        raise AgentResultError("missing contributor generation blocker")

    return GenerationResult(
        slug=slug,
        status=status,
        blocker_kind=blocker_kind,
        decision_category=decision_category,
        contract_area=contract_area,
        blocker_basis=blocker_basis,
        public_blocker=public_blocker,
        summary=summary,
        validation_commands=validation_commands,
        validation_results=tuple(validation_results),
        warning_dispositions=tuple(warning_dispositions),
        correction_count=correction_count,
        changed_paths=changed_paths,
    )


def recover_generation_result(
    value: object, *, expected_correction_count: int
) -> tuple[dict[str, Any], GenerationResult, str | None]:
    """Accept generated reports for review; preserve malformed output in errors."""

    try:
        result = parse_generation_result(
            value,
            expected_correction_count=expected_correction_count,
            allow_incomplete_validation=True,
        )
    except AgentResultError as error:
        contract_error = str(error)
    else:
        return _decode_object(value, "generation"), result, None

    if contract_error == "validation commands and results do not match" and len(
        _decode_object(value, "generation")["validation_commands"]
    ) == len(_decode_object(value, "generation")["validation_results"]):
        # These are two redundant descriptions of the same checks. Keep the
        # individual results, including failures, as the source of command text.
        # Workflow static/compiler validation and independent review still run.
        normalized = dict(_decode_object(value, "generation"))
        normalized["validation_commands"] = [
            entry["command"] for entry in normalized["validation_results"]
        ]
        try:
            result = parse_generation_result(
                normalized, expected_correction_count=expected_correction_count,
                allow_incomplete_validation=True,
            )
        except AgentResultError:
            pass
        else:
            return normalized, result, contract_error

    feedback = agent_result_feedback(value)
    prefix = f"Workflow structured-result contract error: {contract_error}."
    if feedback:
        prefix += "\n\nAgent-provided feedback:\n\n"
    available = MAX_MARKDOWN_CHARS - len(prefix)
    if len(feedback) > available:
        omitted = len(feedback) - available
        suffix = f"\n\n[Raw Agent output exceeded the Discussion limit; {omitted} characters remain in the private run artifact.]"
        feedback = feedback[: max(0, available - len(suffix))] + suffix
    raise AgentResultError(prefix + feedback)


def agent_result_feedback(value: object, *, full_report: bool = False) -> str:
    """Preserve the Agent's explanation independently of result validity."""
    decoded: dict[str, Any] | None
    try:
        decoded = _decode_object(value, "agent")
    except AgentResultError:
        decoded = None

    feedback = ""
    if decoded is not None:
        candidate = decoded.get("public_blocker")
        if not full_report and type(candidate) is str and candidate.strip():
            feedback = candidate.strip()
        elif decoded:
            feedback = json.dumps(decoded, ensure_ascii=False, indent=2, sort_keys=True)
    elif type(value) is bytes:
        feedback = value.decode("utf-8", errors="backslashreplace").strip()
    elif type(value) is str:
        feedback = value.strip()
    return "".join(
        character
        if (
            (ord(character) >= 32 and not 127 <= ord(character) <= 159)
            or character in "\t\r\n"
        )
        else f"\\u{ord(character):04x}"
        for character in feedback
    )


def parse_review_result(
    value: object,
    *,
    expected_pass: ReviewPass | None = None,
    expected_correction_count: int | None = None,
) -> ReviewResult:
    payload = _exact_object(_decode_object(value, "review"), _REVIEW_KEYS, "review")
    review_pass = _enum(ReviewPass, payload["review_pass"], "review pass")
    decision = _enum(ReviewDecision, payload["decision"], "review decision")
    (
        blocker_kind,
        decision_category,
        contract_area,
        blocker_basis,
        public_blocker,
    ) = _parse_blocker_contract(payload, "review")
    if expected_pass is not None and (
        type(expected_pass) is not ReviewPass or review_pass is not expected_pass
    ):
        raise AgentResultError("review pass mismatch")
    if expected_correction_count is not None:
        count = _bounded_int(
            expected_correction_count, "expected_correction_count", 0, 2
        )
        expected_for_pass = 0 if review_pass is ReviewPass.INITIAL else 1
        if count != expected_for_pass:
            raise AgentResultError("review correction round mismatch")

    findings: list[ReviewFinding] = []
    for item in _list(payload["findings"], "findings"):
        finding = _exact_object(item, _FINDING_KEYS, "review finding")
        findings.append(
            ReviewFinding(
                severity=_enum(FindingSeverity, finding["severity"], "finding severity"),
                evidence=_text(finding["evidence"], "finding evidence"),
                requirement=_text(finding["requirement"], "finding requirement"),
                required_correction=_text(
                    finding["required_correction"], "finding required correction"
                ),
            )
        )
    checks_rerun = tuple(
        _text(item, "check rerun")
        for item in _list(payload["checks_rerun"], "checks_rerun", allow_empty=False)
    )
    residual_risks = tuple(
        _text(item, "residual risk")
        for item in _list(payload["residual_risks"], "residual_risks", allow_empty=False)
    )
    material = [
        item
        for item in findings
        if item.severity in {FindingSeverity.BLOCKER, FindingSeverity.MAJOR}
    ]
    blockers = [item for item in findings if item.severity is FindingSeverity.BLOCKER]
    if decision is ReviewDecision.PASS and material:
        raise AgentResultError("PASS cannot contain BLOCKER or MAJOR findings")
    if decision is ReviewDecision.CHANGES_REQUIRED and not material:
        raise AgentResultError("CHANGES_REQUIRED requires a material finding")
    if decision is ReviewDecision.BLOCKED and not blockers:
        raise AgentResultError("BLOCKED requires blocker evidence")
    if decision is ReviewDecision.BLOCKED:
        if blocker_kind is BlockerKind.NONE:
            raise AgentResultError("inconsistent BLOCKED review blocker")
        if blocker_kind is BlockerKind.CONTRIBUTOR_INPUT:
            if not public_blocker.strip():
                raise AgentResultError("missing contributor review blocker")
        elif not public_blocker.strip():
            raise AgentResultError("missing internal review blocker summary")
    elif blocker_kind is not BlockerKind.NONE or public_blocker:
        raise AgentResultError("non-blocked review may not request input")

    return ReviewResult(
        review_pass=review_pass,
        decision=decision,
        blocker_kind=blocker_kind,
        decision_category=decision_category,
        contract_area=contract_area,
        blocker_basis=blocker_basis,
        public_blocker=public_blocker,
        findings=tuple(findings),
        checks_rerun=checks_rerun,
        residual_risks=residual_risks,
    )


def effective_review_decision(result: ReviewResult) -> ReviewDecision:
    """Route reviewer-owned implementation blockers through automatic repair."""

    if type(result) is not ReviewResult:
        raise ValueError("invalid review result")
    if (
        result.decision is ReviewDecision.BLOCKED
        and result.blocker_kind is BlockerKind.INTERNAL
    ):
        return ReviewDecision.CHANGES_REQUIRED
    return result.decision


def _durable_success_state(state: TaskState) -> None:
    try:
        state.to_dict()
    except (AttributeError, TypeError, ValueError):
        raise AgentResultError("invalid durable publication State") from None
    if state.phase not in {Phase.PUBLISHING, Phase.PUBLISHED} or state.result not in {
        FinalStatus.PASS,
        FinalStatus.REVIEWED_WITH_FINAL_CORRECTIONS,
    }:
        raise AgentResultError("ineligible durable publication State")


def _normalize_durable_none_result(
    value: object,
    *,
    state: TaskState,
    keys: frozenset[str],
    contract: str,
) -> dict[str, Any]:
    payload = _decode_object(value, contract)
    if set(payload) == keys:
        return payload
    missing = keys - set(payload)
    if missing == {"decision_category"}:
        required_none_fields = {
            "contract_area": ContractArea.NONE.value,
            "blocker_basis": {
                "proposal_gap_or_contradiction": "",
                "official_evidence_gap": "",
                "material_resolutions": [],
                "no_default_reason": "",
                "public_question": "",
                "decision_impact": "",
            },
        }
    elif (
        missing == {"decision_category", "contract_area", "blocker_basis"}
        and state.skills.commit == AUTOMATIC_FLOW_BASE_SKILLS_COMMIT
    ):
        required_none_fields = {}
    else:
        raise AgentResultError(f"invalid durable {contract} result object")
    if (
        payload.get("blocker_kind") != BlockerKind.NONE.value
        or any(
            payload.get(name) != expected
            for name, expected in required_none_fields.items()
        )
        or payload.get("public_blocker") != ""
    ):
        raise AgentResultError(f"invalid legacy durable {contract} result")
    normalized = dict(payload)
    normalized["decision_category"] = DecisionCategory.NONE.value
    normalized.setdefault("contract_area", ContractArea.NONE.value)
    normalized.setdefault(
        "blocker_basis",
        {
            "proposal_gap_or_contradiction": "",
            "official_evidence_gap": "",
            "material_resolutions": [],
            "no_default_reason": "",
            "public_question": "",
            "decision_impact": "",
        },
    )
    return normalized


def parse_durable_generation_result(
    value: object,
    *,
    state: TaskState,
    expected_correction_count: int | None = None,
) -> GenerationResult:
    """Parse a successful persisted generation ledger during publication recovery."""

    _durable_success_state(state)
    payload = _normalize_durable_none_result(
        value,
        state=state,
        keys=_GENERATION_KEYS,
        contract="generation",
    )
    result = parse_generation_result(
        payload,
        expected_correction_count=expected_correction_count,
    )
    if (
        result.status is not GenerationStatus.READY
        or result.blocker_kind is not BlockerKind.NONE
        or result.decision_category is not DecisionCategory.NONE
    ):
        raise AgentResultError("durable generation result was not successful")
    return result


def parse_durable_review_result(
    value: object,
    *,
    state: TaskState,
    expected_pass: ReviewPass,
    expected_correction_count: int | None = None,
) -> ReviewResult:
    """Parse a successful-lifecycle persisted review during publication recovery."""

    _durable_success_state(state)
    payload = _normalize_durable_none_result(
        value,
        state=state,
        keys=_REVIEW_KEYS,
        contract="review",
    )
    result = parse_review_result(
        payload,
        expected_pass=expected_pass,
        expected_correction_count=expected_correction_count,
    )
    if effective_review_decision(result) is ReviewDecision.BLOCKED:
        raise AgentResultError("durable review result was not successful")
    return result


def derive_final_status(
    initial_decision: ReviewDecision,
    rereview_decision: ReviewDecision | None,
    final_correction_performed: bool,
) -> FinalStatus:
    if type(initial_decision) is not ReviewDecision:
        raise ValueError("invalid initial review decision")
    if rereview_decision is not None and type(rereview_decision) is not ReviewDecision:
        raise ValueError("invalid re-review decision")
    if type(final_correction_performed) is not bool:
        raise ValueError("invalid final correction flag")

    if initial_decision is ReviewDecision.PASS:
        if rereview_decision is not None or final_correction_performed:
            raise ValueError("PASS cannot have corrections or re-review")
        return FinalStatus.PASS
    if initial_decision is ReviewDecision.BLOCKED:
        if rereview_decision is not None or final_correction_performed:
            raise ValueError("BLOCKED cannot have corrections or re-review")
        return FinalStatus.BLOCKED

    if rereview_decision is None:
        if final_correction_performed:
            raise ValueError("final correction requires a re-review finding")
        raise ValueError("initial changes require correction and re-review")
    if rereview_decision is ReviewDecision.PASS:
        if final_correction_performed:
            raise ValueError("PASS re-review cannot have a final correction")
        return FinalStatus.PASS
    if rereview_decision is ReviewDecision.BLOCKED:
        if final_correction_performed:
            raise ValueError("BLOCKED re-review cannot have a final correction")
        return FinalStatus.BLOCKED
    if not final_correction_performed:
        raise ValueError("second material finding requires final correction round two")
    return FinalStatus.REVIEWED_WITH_FINAL_CORRECTIONS
