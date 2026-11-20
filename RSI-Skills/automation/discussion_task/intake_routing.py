"""Parse proposal intake data without treating prose or examples as instructions.

The two recorded answers determine the pipeline; a Science contract cannot
override them. Legacy proposals without either answer retain their original
contract-based routing. Contract syntax and completeness are checked separately
by the Science controller and validator.
"""
from __future__ import annotations

from dataclasses import dataclass
import re


DOMAIN_LABELS = {"AI4AI": "general task", "AI4Sci": "science task"}
_FIELDS = ("Domain", "Involves model training")
_SCHEMA = re.compile(r'^schema_version:\s*[\'\"]?rsi-science-contract/[^\n]+$', re.M)


@dataclass(frozen=True)
class IntakeAnswers:
    domain: str | None
    involves_model_training: bool | None
    explicit: bool

    @property
    def pipeline(self) -> str:
        return "science" if self.domain == "AI4Sci" and self.involves_model_training is False else "general"

    @property
    def discussion_label(self) -> str:
        return DOMAIN_LABELS.get(self.domain, "general task")

    @property
    def discussion_labels(self) -> tuple[str, ...]:
        return (self.discussion_label,)


@dataclass(frozen=True)
class IntakeRoute(IntakeAnswers):
    contract: str | None


# Reuse the bundled intake parser in both the controller and task validator.
import importlib.util
from pathlib import Path
_spec = importlib.util.spec_from_file_location("rsi_proposal_metadata",
    Path(__file__).resolve().parents[2] / ".agents/skills/task-intake/scripts/proposal_metadata.py")
_metadata = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_metadata)
_markdown_parts = _metadata._markdown_parts
is_benchmark = _metadata.is_benchmark
validate_benchmark_proposal = _metadata.validate_benchmark_proposal


def contract_text(proposal: str) -> str | None:
    _, blocks = _markdown_parts(proposal)
    matches = [block for block in blocks if _SCHEMA.search(block)]
    if len(matches) > 1:
        raise ValueError("ambiguous Science contracts; expected exactly one")
    return matches[0] if matches else None


def intake_answers(proposal: str) -> IntakeAnswers:
    """Read only explicit answers, independently of contract validity.

    Label reconciliation can use this before rejecting an incompatible or
    missing contract: AI4Sci retains its scientific domain even when training
    sends it through the General pipeline.
    """
    lines, _ = _markdown_parts(proposal)
    answers = {}
    for line in lines:
        stripped = line.strip()
        # Recognize noncanonical spellings as malformed, not legacy absence.
        section = stripped.lstrip("|").split("|", 1)[0].strip()
        section = section.replace("*", "").replace("_", "").replace("`", "")
        if " ".join(section.split()).casefold() != "task type":
            continue
        cells = [cell.strip() for cell in stripped[1:-1].split("|")]
        if (not stripped.startswith("|") or not stripped.endswith("|")
                or len(cells) != 3 or cells[0] != "Task Type" or cells[1] not in _FIELDS):
            raise ValueError("malformed Task Type row; use the canonical intake table rows")
        field, value = cells[1:]
        if field in answers:
            raise ValueError(f"duplicate Task Type field: {field}")
        answers[field] = value
    if not answers:
        return IntakeAnswers(None, None, False)
    if set(answers) != set(_FIELDS):
        raise ValueError("incomplete Task Type metadata; Domain and Involves model training are both required")
    if answers["Domain"] not in DOMAIN_LABELS:
        raise ValueError("unknown Task Type Domain")
    if answers["Involves model training"] not in {"Yes", "No"}:
        raise ValueError("Task Type Involves model training must be Yes or No")
    return IntakeAnswers(answers["Domain"], answers["Involves model training"] == "Yes", True)


def parse_intake(proposal: str) -> IntakeRoute:
    """Resolve trusted routing and reject explicit answer/contract conflicts."""
    answers = intake_answers(proposal)
    contract = contract_text(proposal)
    if not answers.explicit and contract is not None:
        # Previously approved proposals, including X Discussion #34, predate
        # the entry-point rows. Preserve those exact contracts and their route.
        answers = IntakeAnswers("AI4Sci", False, False)
    benchmark = is_benchmark(proposal)
    if benchmark and (answers.pipeline != "science" or not answers.explicit or contract is not None):
        raise ValueError("Benchmark table conflicts with intake answers or a duplicate YAML contract")
    if answers.pipeline == "science" and contract is None and not benchmark:
        raise ValueError("Science proposal requires a Benchmark table or complete Discovery YAML contract")
    if answers.pipeline == "general" and contract is not None:
        raise ValueError("General intake answers conflict with the embedded Science contract")
    return IntakeRoute(answers.domain, answers.involves_model_training, answers.explicit, contract)
