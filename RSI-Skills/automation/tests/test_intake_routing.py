"""Recorded answer pairs, rather than example prose, control the pipeline."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys

import pytest

from automation.discussion_task.pipeline import contract_text, intake_answers, materialize, parse_intake, select


CONTRACT = 'schema_version: rsi-science-contract/0.7-draft\ntask_id: routing-test\n'
SCIENCE = '```yaml\n' + CONTRACT + '```\n'


def rows(domain="AI4Sci", training="No"):
    return (f"| Task Type | Domain | {domain} |\n"
            f"| Task Type | Involves model training | {training} |\n")


@pytest.mark.parametrize("domain,training,expected,label", [
    ("AI4AI", "Yes", "general", "general task"),
    ("AI4AI", "No", "general", "general task"),
    ("AI4Sci", "Yes", "general", "science task"),
    ("AI4Sci", "No", "science", "science task"),
])
def test_complete_routing_matrix_keeps_domain_label_independent(domain, training, expected, label):
    body = rows(domain, training) + (SCIENCE if expected == "science" else "")
    parsed = parse_intake(body)
    assert parsed.explicit
    assert parsed.domain == domain
    assert parsed.involves_model_training is (training == "Yes")
    assert parsed.pipeline == select(body) == expected
    assert parsed.discussion_label == label
    assert parsed.discussion_labels == (label,)
    assert parsed.contract == (CONTRACT if expected == "science" else None)


@pytest.mark.parametrize("domain,training", [("AI4AI", "Yes"), ("AI4AI", "No"), ("AI4Sci", "Yes")])
def test_contract_cannot_override_explicit_general_answers(domain, training):
    body = rows(domain, training) + SCIENCE
    assert intake_answers(body).pipeline == "general"
    with pytest.raises(ValueError, match="conflict"):
        parse_intake(body)


@pytest.mark.parametrize("body", [rows("AI4Sci", "Yes") + SCIENCE, rows("AI4Sci", "No")])
def test_domain_label_can_be_read_before_rejecting_contract_conflict_or_absence(body):
    assert intake_answers(body).discussion_label == "science task"
    with pytest.raises(ValueError):
        parse_intake(body)


@pytest.mark.parametrize("extra", [
    "| Task Type | Domain | AI4Sci |\n",
    "| Task Type | Domain | AI4AI |\n",
    "| Task Type | Involves model training | No |\n",
    "| Task Type | Involves model training | Yes |\n",
])
def test_duplicate_and_conflicting_rows_reject_before_any_route(extra):
    with pytest.raises(ValueError, match="duplicate"):
        parse_intake(rows() + extra + SCIENCE)


@pytest.mark.parametrize("body", [
    "| Task Type | Domain | AI4AI |\n",
    "| Task Type | Domain | AI4Sci |\n" + SCIENCE,
    "| Task Type | Involves model training | No |\n" + SCIENCE,
])
def test_partial_explicit_metadata_never_receives_legacy_fallback(body):
    with pytest.raises(ValueError, match="both required"):
        parse_intake(body)


@pytest.mark.parametrize("body", [
    rows("Physics", "No"), rows("AI4Sci", "Maybe"), rows("AI4Sci", ""),
    rows("AI4Sci", "no"), rows("AI4AI", "Yes (fine-tuning)"),
    rows("AI4Sci", "No").replace("| Task Type | Domain", "| Task Type | Pipeline"),
    rows("AI4Sci", "No").replace("| Task Type |", "| **Task Type** |"),
    rows("AI4AI", "Yes").replace("Task Type", "Task  Type"),
    rows("AI4AI", "Yes").replace("Task Type", "Task\tType"),
    rows("AI4AI", "Yes").replace("Task Type", "Task\u00a0Type"),
    rows("AI4Sci", "No").replace("| Task Type |", "|| Task Type |"),
    rows("AI4Sci", "No").replace("| Task Type |", "Task Type |"),
    rows("AI4Sci", "No").replace("| Domain |", "| Domain | extra |"),
])
def test_unknown_or_noncanonical_explicit_metadata_is_rejected(body):
    with pytest.raises(ValueError):
        parse_intake(body + SCIENCE)


@pytest.mark.parametrize("opening,closing", [
    ("```text", "```"), ("````text", "````"), ("~~~text", "~~~"),
    ("  `````markdown", "  ``````"),
])
def test_fenced_example_rows_do_not_conflict_with_real_answers(opening, closing):
    body = rows("AI4AI", "Yes") + opening + "\n" + rows() + closing + "\n"
    assert select(body) == "general"


@pytest.mark.parametrize("opening,closing", [("````text", "````"), ("~~~text", "~~~")])
def test_nested_contract_example_is_not_a_live_contract(opening, closing):
    body = rows("AI4AI", "No") + opening + "\n" + SCIENCE + rows() + closing + "\n"
    assert contract_text(body) is None
    assert select(body) == "general"


def test_fenced_examples_cannot_complete_a_partial_real_answer_pair():
    body = "| Task Type | Domain | AI4Sci |\n```text\n" + rows() + "```\n" + SCIENCE
    with pytest.raises(ValueError, match="both required"):
        parse_intake(body)


def test_unclosed_and_indented_code_cannot_supply_intake_rows():
    assert not intake_answers("```text\n" + rows()).explicit
    assert not intake_answers("    " + rows().replace("\n", "\n    ")).explicit


def test_legacy_general_and_science_are_supported_without_inventing_explicit_answers():
    general = parse_intake("A legacy model development proposal.\n")
    assert not general.explicit and general.domain is None and general.pipeline == "general"
    science = parse_intake(SCIENCE)
    assert not science.explicit and science.domain == "AI4Sci" and science.pipeline == "science"
    assert science.discussion_label == "science task"
    assert science.contract == CONTRACT


def test_retained_discussion_34_is_unchanged_by_intake_resolution():
    data = json.loads((Path(__file__).parent / "fixtures/science-discussion-34.json").read_text())
    route = parse_intake(data["body"])
    assert not route.explicit and route.pipeline == "science"
    assert hashlib.sha256(route.contract.encode()).hexdigest() == (
        "ac2dec326a2cb00db5a700c347755ab611a86bbb2b4e281a103cde5e721f41ae")


def test_contract_extraction_and_materialization_preserve_crlf_and_whitespace(tmp_path):
    raw = CONTRACT.replace("\n", "\r\n") + "\r\n# exact approved bytes  \r\n"
    body = rows() + "~~~yaml\r\n" + raw + "~~~\r\n"
    assert parse_intake(body).contract == raw
    proposal = tmp_path / "proposal.md"
    proposal.write_bytes(body.encode())
    skills = Path(__file__).resolve().parents[2] / ".agents/skills"
    materialize(proposal, tmp_path, skills)
    assert (tmp_path / "science-contract.yaml").read_bytes() == raw.encode()


def test_worker_script_path_invocation_can_import_routing(tmp_path):
    proposal = tmp_path / "proposal.md"
    proposal.write_text(rows("AI4Sci", "Yes"))
    script = Path(__file__).resolve().parents[2] / "automation/discussion_task/pipeline.py"
    result = subprocess.run([sys.executable, str(script), "prepare", str(proposal)],
                            cwd=tmp_path, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["pipeline"] == "general"


@pytest.mark.parametrize("track", [None, "scientific_discovery", "benchmark"])
@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_single_proposal_preserves_full_contract_for_task_build(tmp_path, track, newline):
    fixture = json.loads((Path(__file__).parent / "fixtures/science-discussion-34.json").read_text())
    contract = contract_text(fixture["body"])
    assert contract is not None
    if track is not None:
        contract = contract.replace("rsi-science-contract/0.7-draft", "rsi-science-contract/0.8-draft")
        contract += f"science_track: {track}\n"
    contract = contract.replace("\r\n", "\n").replace("\n", newline)
    # One maintained source, including a full real-format contract. No sidecar.
    fence = "`" * max(4, max((len(part) for part in contract.split() if set(part) == {"`"}), default=0) + 1)
    body = ("# Science proposal\n\n" + rows() +
            "\n## Research overview\nA concise overview; detailed conditions occur once below.\n" +
            "\n## Task specification\n" + fence + "yaml\n" + contract + fence + "\n")
    proposal = tmp_path / "proposal.md"
    proposal.write_bytes(body.encode())
    output = tmp_path / "run"
    output.mkdir()
    skills = Path(__file__).resolve().parents[2] / ".agents/skills"
    result = materialize(proposal, output, skills)
    assert result["pipeline"] == "science"
    assert result["proposal_sha256"] == hashlib.sha256(body.encode()).hexdigest()
    assert (output / "science-contract.yaml").read_bytes() == contract.encode()
    assert proposal.read_bytes() == body.encode()
    assert not (tmp_path / "science-contract.yaml").exists()
