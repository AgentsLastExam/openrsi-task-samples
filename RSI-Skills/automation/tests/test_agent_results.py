from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from automation.discussion_task.agent_results import (
    MAX_MARKDOWN_CHARS,
    MAX_TEXT_CHARS,
    AgentResultError,
    AssumptionsStatus,
    BlockerBasis,
    BlockerKind,
    ContractArea,
    DecisionCategory,
    GenerationStatus,
    ReviewDecision,
    ReviewPass,
    derive_final_status,
    effective_review_decision,
    parse_assumptions_result,
    parse_generation_result,
    parse_review_result,
    recover_generation_result,
    render_contributor_blocker,
)
from automation.discussion_task.models import FinalStatus

ROOT = Path(__file__).resolve().parents[2]



def empty_blocker_basis() -> dict[str, object]:
    return {
        "proposal_gap_or_contradiction": "",
        "official_evidence_gap": "",
        "material_resolutions": [],
        "no_default_reason": "",
        "public_question": "",
        "decision_impact": "",
    }


def contributor_blocker_basis() -> dict[str, object]:
    return {
        "proposal_gap_or_contradiction": (
            "The accepted proposal does not select a fixed primary reward metric."
        ),
        "official_evidence_gap": (
            "Official immutable repository evidence documents both metrics but does not "
            "select one for this task."
        ),
        "material_resolutions": [
            "Use exact-match accuracy as the primary reward metric.",
            "Use normalized accuracy as the primary reward metric.",
        ],
        "no_default_reason": (
            "No documented default chooses between the two scientifically distinct metrics."
        ),
        "public_question": (
            "Which primary reward metric should the task use: exact-match accuracy or "
            "normalized accuracy?"
        ),
        "decision_impact": (
            "The selected metric determines which candidate behavior is rewarded and "
            "therefore changes the scientific task contract."
        ),
    }


def contributor_blocker(
    area: str = "EVALUATION_REWARD",
) -> dict[str, object]:
    basis = contributor_blocker_basis()
    categories = {
        "RESEARCH_QUESTION": "CONTRIBUTOR_RESEARCH_QUESTION",
        "BASELINE": "CONTRIBUTOR_BASELINE",
        "EVALUATION_REWARD": "CONTRIBUTOR_EVALUATION_REWARD",
        "ACTION_SPACE": "CONTRIBUTOR_ACTION_SPACE",
        "DATA_BOUNDARY": "CONTRIBUTOR_DATA_BOUNDARY",
        "NETWORK_BOUNDARY": "CONTRIBUTOR_NETWORK_BOUNDARY",
        "COMPUTE_CONTRACT": "CONTRIBUTOR_COMPUTE_CONTRACT",
        "NONE": "CONTRIBUTOR_EVALUATION_REWARD",
    }
    return {
        "blocker_kind": "CONTRIBUTOR_INPUT",
        "decision_category": categories[area],
        "contract_area": area,
        "blocker_basis": basis,
        "public_blocker": (
            "Which primary reward metric should the task use: exact-match accuracy or "
            "normalized accuracy?\n\nImpact: The selected metric determines which "
            "candidate behavior is rewarded and therefore changes the scientific task "
            "contract."
        ),
    }


def assumptions_payload(**changes: object) -> dict[str, object]:
    value: dict[str, object] = {
        "mode": "ASSUMPTION_REVIEW",
        "status": "READY",
        "confirmation_markdown": "Confirm the fixed metric and candidate-owned files.",
        "evidence_markdown": "The official immutable source supports the packaging plan.",
        "assumptions_markdown": "The evaluator scores only the submitted candidate.",
        "handoff_markdown": "Preserve this private handoff for later stages.",
        "blockers": [],
        "blocker_kind": "NONE",
        "decision_category": "NONE",
        "contract_area": "NONE",
        "blocker_basis": empty_blocker_basis(),
        "public_blocker": "",
        "task_files_written": False,
    }
    value.update(changes)
    return value


def test_parse_assumptions_result_preserves_private_handoff() -> None:
    payload = assumptions_payload()
    payload["handoff_markdown"] = "# Handoff\n\nUse source commit `abc123`."
    assert parse_assumptions_result(payload).handoff_markdown == payload["handoff_markdown"]


@pytest.mark.parametrize("value", ["", "\x00", "\ud800"])
def test_parse_assumptions_result_rejects_invalid_handoff(value: str) -> None:
    payload = assumptions_payload()
    payload["handoff_markdown"] = value
    with pytest.raises(AgentResultError):
        parse_assumptions_result(payload)


def generation_payload(**changes: object) -> dict[str, object]:
    value: dict[str, object] = {
        "slug": "metric-tuning",
        "status": "READY",
        "blocker_kind": "NONE",
        "decision_category": "NONE",
        "contract_area": "NONE",
        "blocker_basis": empty_blocker_basis(),
        "public_blocker": "",
        "summary": "Generated and statically validated the confirmed task package.",
        "validation_commands": [
            "python3 validator.py /workspace/output/metric-tuning --harness-root /workspace/RSI-Harness"
        ],
        "validation_results": [
            {
                "command": "python3 validator.py /workspace/output/metric-tuning --harness-root /workspace/RSI-Harness",
                "outcome": "PASS",
                "details": "Static validation and compiler validation passed.",
            }
        ],
        "warning_dispositions": [
            {
                "warning": "Shared Base/Judge runtime remains a limitation.",
                "disposition": "ACCEPTED",
                "evidence": "The maintainer README describes the residual risk.",
            }
        ],
        "correction_count": 0,
        "changed_paths": [
            "metric-tuning/task.toml",
            "metric-tuning/instruction.md",
            "metric-tuning/README.md",
            "metric-tuning/environment/Dockerfile",
            "metric-tuning/tests/test.sh",
            "metric-tuning/solution/solve.sh",
        ],
    }
    value.update(changes)
    return value


def test_generation_accepts_github_safe_slug_with_more_than_three_tokens() -> None:
    payload = generation_payload(slug="search-r1-rollout-reward")
    payload["changed_paths"] = [
        path.replace("metric-tuning/", "search-r1-rollout-reward/")
        for path in payload["changed_paths"]
    ]

    assert parse_generation_result(payload).slug == "search-r1-rollout-reward"


def test_generation_contract_failure_raises_with_complete_agent_feedback() -> None:
    report = (
        "Unresolved requirement: package name and output directory disagree.\n\n"
        "Evidence: task.toml names rsi/example-task.\n\n"
        "Attempts: renamed the task once; compiler output still reports the mismatch."
    )
    payload = generation_payload(
        slug="Invalid_slug",
        status="BLOCKED",
        blocker_kind="INTERNAL",
        decision_category="IMPLEMENTATION_WORKFLOW",
        public_blocker=report,
        summary="Generation stopped after a structured-result contract failure.",
        changed_paths=[],
    )

    with pytest.raises(AgentResultError) as captured:
        recover_generation_result(payload, expected_correction_count=0)

    assert "invalid slug" in str(captured.value)
    assert report in str(captured.value)


@pytest.mark.parametrize("correction_count", [0, 1, 2])
@pytest.mark.parametrize("incomplete", ["FAIL", "NOT_RUN", "BLOCKED_WARNING"])
def test_generation_validation_failures_reach_review_without_becoming_pass(
    correction_count: int, incomplete: str
) -> None:
    payload = generation_payload(correction_count=correction_count)
    if incomplete == "BLOCKED_WARNING":
        payload["warning_dispositions"][0]["disposition"] = "BLOCKED"
    else:
        payload["validation_results"][0]["outcome"] = incomplete
        payload["validation_results"][0]["details"] = "Full validator diagnostics."

    preserved, result, contract_error = recover_generation_result(
        payload, expected_correction_count=correction_count
    )

    assert preserved == payload
    assert contract_error is None
    assert result.status is GenerationStatus.READY
    assert result.blocker_kind is BlockerKind.NONE
    assert result.validation_results[0].outcome.value == payload["validation_results"][0]["outcome"]
    assert result.warning_dispositions[0].disposition.value == payload["warning_dispositions"][0]["disposition"]
    # Final publication and durable recovery still require a complete result.
    with pytest.raises(AgentResultError, match="inconsistent READY generation result"):
        parse_generation_result(preserved)


@pytest.mark.parametrize(
    "changes",
    [
        {"slug": "Invalid_slug"},
        {"changed_paths": []},
        {"correction_count": 1},
        {"public_blocker": "Please decide this implementation detail."},
    ],
)
def test_generation_review_recovery_still_rejects_invalid_contracts(changes) -> None:
    payload = generation_payload(**changes)
    payload["validation_results"][0]["outcome"] = "FAIL"
    with pytest.raises(AgentResultError):
        recover_generation_result(payload, expected_correction_count=0)


def finding(severity: str = "MINOR") -> dict[str, str]:
    return {
        "severity": severity,
        "evidence": "metric-tuning/README.md: validation section",
        "requirement": "The handoff must distinguish static and execution checks.",
        "required_correction": "Clarify which execution checks remain pending.",
    }


def review_payload(**changes: object) -> dict[str, object]:
    value: dict[str, object] = {
        "review_pass": "INITIAL",
        "decision": "PASS",
        "blocker_kind": "NONE",
        "decision_category": "NONE",
        "contract_area": "NONE",
        "blocker_basis": empty_blocker_basis(),
        "public_blocker": "",
        "findings": [finding()],
        "checks_rerun": ["Static validator and Harness compiler: PASS"],
        "residual_risks": ["Docker and GPU execution remain pending."],
    }
    value.update(changes)
    return value


def _json_values_equal(left: object, right: object) -> bool:
    if isinstance(left, bool) or isinstance(right, bool):
        return type(left) is type(right) and left == right
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        return left == right
    return type(left) is type(right) and left == right


def _schema_node_accepts(schema: dict[str, object], value: object) -> bool:
    if "const" in schema and not _json_values_equal(value, schema["const"]):
        return False
    if "enum" in schema and not any(
        _json_values_equal(value, candidate) for candidate in schema["enum"]  # type: ignore[union-attr]
    ):
        return False

    schema_type = schema.get("type")
    if schema_type == "object":
        if type(value) is not dict:
            return False
        required = schema.get("required", [])
        if not all(key in value for key in required):  # type: ignore[union-attr]
            return False
        properties = schema.get("properties", {})
        if schema.get("additionalProperties") is False and any(
            key not in properties for key in value  # type: ignore[operator,union-attr]
        ):
            return False
        return all(
            key not in value
            or _schema_node_accepts(child, value[key])  # type: ignore[arg-type,index]
            for key, child in properties.items()  # type: ignore[union-attr]
        )
    if schema_type == "array":
        if type(value) is not list:
            return False
        if len(value) < schema.get("minItems", 0):  # type: ignore[operator]
            return False
        if len(value) > schema.get("maxItems", len(value)):  # type: ignore[operator]
            return False
        if schema.get("uniqueItems") and any(
            _json_values_equal(item, earlier)
            for index, item in enumerate(value)
            for earlier in value[:index]
        ):
            return False
        items = schema.get("items")
        return items is None or all(
            _schema_node_accepts(items, item) for item in value  # type: ignore[arg-type]
        )
    if schema_type == "string":
        if type(value) is not str:
            return False
        if len(value) < schema.get("minLength", 0):  # type: ignore[operator]
            return False
        if len(value) > schema.get("maxLength", len(value)):  # type: ignore[operator]
            return False
        pattern = schema.get("pattern")
        return pattern is None or re.search(pattern, value) is not None  # type: ignore[arg-type]
    if schema_type == "boolean":
        return type(value) is bool
    if schema_type == "integer":
        # JSON Schema models mathematical integers, so a decoded 1.0 is valid here.
        if not (
            type(value) is int
            or (type(value) is float and value.is_integer())
        ):
            return False
        return schema.get("minimum", value) <= value <= schema.get("maximum", value)  # type: ignore[operator]
    return True


def schema_accepts(name: str, payload: dict[str, object]) -> bool:
    schema = json.loads((ROOT / "automation/schemas" / name).read_text(encoding="utf-8"))
    return _schema_node_accepts(schema, payload)


def test_valid_results_are_parsed_into_immutable_typed_contracts() -> None:
    assumptions = parse_assumptions_result(assumptions_payload())
    generation = parse_generation_result(generation_payload(), expected_correction_count=0)
    review = parse_review_result(
        json.dumps(review_payload()),
        expected_pass=ReviewPass.INITIAL,
        expected_correction_count=0,
    )

    assert assumptions.status is AssumptionsStatus.READY
    assert assumptions.task_files_written is False
    assert generation.status is GenerationStatus.READY
    assert generation.correction_count == 0
    assert review.review_pass is ReviewPass.INITIAL
    assert review.decision is ReviewDecision.PASS


def test_render_contributor_blocker_uses_the_public_question_and_impact() -> None:
    basis = BlockerBasis(
        proposal_gap_or_contradiction="Proposal lacks a fixed reward metric.",
        official_evidence_gap="Official evidence does not select a metric.",
        material_resolutions=("Use exact-match accuracy.", "Use normalized accuracy."),
        no_default_reason="No documented default selects a metric.",
        public_question="Which reward metric should be primary?",
        decision_impact="The metric changes the task's success criterion.",
    )

    assert render_contributor_blocker(basis) == (
        "Which reward metric should be primary?\n\nImpact: The metric changes the "
        "task's success criterion."
    )


@pytest.mark.parametrize(
    ("area", "resolution_count"),
    [
        ("RESEARCH_QUESTION", 2),
        ("BASELINE", 3),
        ("EVALUATION_REWARD", 2),
        ("ACTION_SPACE", 3),
        ("DATA_BOUNDARY", 2),
        ("NETWORK_BOUNDARY", 3),
        ("COMPUTE_CONTRACT", 2),
    ],
)
def test_each_contributor_owned_area_accepts_a_complete_basis(
    area: str, resolution_count: int
) -> None:
    contract = contributor_blocker(area)
    basis = contract["blocker_basis"]
    assert isinstance(basis, dict)
    if resolution_count == 3:
        basis["material_resolutions"] = [
            "Use exact-match accuracy as the primary reward metric.",
            "Use normalized accuracy as the primary reward metric.",
            "Use F1 score as the primary reward metric.",
        ]

    rendered = (
        "Which primary reward metric should the task use: exact-match accuracy or "
        "normalized accuracy?\n\nImpact: The selected metric determines which candidate "
        "behavior is rewarded and therefore changes the scientific task contract."
    )
    contract["public_blocker"] = rendered
    assumptions = assumptions_payload(
        status="BLOCKED",
        confirmation_markdown="",
        blockers=[rendered],
        **contract,
    )
    generation = generation_payload(status="BLOCKED", changed_paths=[], **contract)
    review = review_payload(
        decision="BLOCKED", findings=[finding("BLOCKER")], **contract
    )

    assert parse_assumptions_result(assumptions).contract_area.value == area
    assert parse_generation_result(generation).contract_area.value == area
    assert parse_review_result(review).contract_area.value == area


@pytest.mark.parametrize(
    ("decision_category", "area"),
    [
        ("CONTRIBUTOR_RESEARCH_QUESTION", "RESEARCH_QUESTION"),
        ("CONTRIBUTOR_BASELINE", "BASELINE"),
        ("CONTRIBUTOR_EVALUATION_REWARD", "EVALUATION_REWARD"),
        ("CONTRIBUTOR_ACTION_SPACE", "ACTION_SPACE"),
        ("CONTRIBUTOR_DATA_BOUNDARY", "DATA_BOUNDARY"),
        ("CONTRIBUTOR_NETWORK_BOUNDARY", "NETWORK_BOUNDARY"),
        ("CONTRIBUTOR_COMPUTE_CONTRACT", "COMPUTE_CONTRACT"),
    ],
)
def test_contributor_decision_category_maps_to_exactly_one_contract_area(
    decision_category: str,
    area: str,
) -> None:
    contract = contributor_blocker(area)
    contract["decision_category"] = decision_category

    parsed = parse_generation_result(
        generation_payload(status="BLOCKED", changed_paths=[], **contract)
    )

    assert parsed.contract_area.value == area
    assert parsed.decision_category.value == decision_category


@pytest.mark.parametrize(
    ("parser", "payload"),
    [
        (parse_assumptions_result, assumptions_payload()),
        (parse_generation_result, generation_payload()),
        (parse_review_result, review_payload()),
    ],
)
def test_ready_or_pass_requires_the_empty_shared_blocker_contract(parser, payload) -> None:
    parsed = parser(payload)

    assert parsed.blocker_kind is BlockerKind.NONE
    assert parsed.decision_category is DecisionCategory.NONE
    assert parsed.contract_area is ContractArea.NONE
    assert parsed.blocker_basis == BlockerBasis("", "", (), "", "", "")
    assert parsed.public_blocker == ""


@pytest.mark.parametrize(
    ("parser", "payload"),
    [
        (parse_assumptions_result, assumptions_payload(blocker_kind="INTERNAL")),
        (parse_generation_result, generation_payload(blocker_kind="INTERNAL")),
        (parse_review_result, review_payload(blocker_kind="INTERNAL")),
    ],
)
def test_ready_or_pass_rejects_a_non_none_blocker_kind(parser, payload) -> None:
    with pytest.raises(AgentResultError):
        parser(payload)


@pytest.mark.parametrize("field", [
    "proposal_gap_or_contradiction",
    "official_evidence_gap",
    "no_default_reason",
    "public_question",
])
def test_contributor_basis_rejects_each_missing_evidence_field(field: str) -> None:
    contract = contributor_blocker()
    basis = contract["blocker_basis"]
    assert isinstance(basis, dict)
    basis[field] = ""

    with pytest.raises(AgentResultError):
        parse_generation_result(generation_payload(status="BLOCKED", changed_paths=[], **contract))


def test_contributor_basis_rejects_only_one_material_resolution() -> None:
    contract = contributor_blocker()
    basis = contract["blocker_basis"]
    assert isinstance(basis, dict)
    basis["material_resolutions"] = ["Use exact-match accuracy as the primary reward metric."]

    with pytest.raises(AgentResultError):
        parse_generation_result(generation_payload(status="BLOCKED", changed_paths=[], **contract))


def test_contributor_basis_rejects_missing_material_resolutions() -> None:
    contract = contributor_blocker()
    basis = contract["blocker_basis"]
    assert isinstance(basis, dict)
    basis["material_resolutions"] = []

    with pytest.raises(AgentResultError):
        parse_generation_result(generation_payload(status="BLOCKED", changed_paths=[], **contract))


def test_contributor_basis_rejects_an_empty_decision_impact() -> None:
    contract = contributor_blocker()
    basis = contract["blocker_basis"]
    assert isinstance(basis, dict)
    basis["decision_impact"] = ""

    with pytest.raises(AgentResultError):
        parse_generation_result(generation_payload(status="BLOCKED", changed_paths=[], **contract))


def test_contributor_basis_rejects_a_none_contract_area_or_mismatched_public_blocker() -> None:
    none_area = contributor_blocker("NONE")
    with pytest.raises(AgentResultError):
        parse_generation_result(generation_payload(status="BLOCKED", changed_paths=[], **none_area))

    mismatch = contributor_blocker()
    mismatch["public_blocker"] = "Which metric should be used?\n\nImpact: This changes it."
    with pytest.raises(AgentResultError):
        parse_generation_result(generation_payload(status="BLOCKED", changed_paths=[], **mismatch))


def test_contributor_basis_rejects_multiple_public_questions() -> None:
    contract = contributor_blocker()
    basis = contract["blocker_basis"]
    assert isinstance(basis, dict)
    basis["public_question"] = "Which metric should be primary? Which metric should be secondary?"

    with pytest.raises(AgentResultError):
        parse_generation_result(generation_payload(status="BLOCKED", changed_paths=[], **contract))


@pytest.mark.parametrize(
    ("decision_category", "implementation_question"),
    [
        ("IMPLEMENTATION_BACKEND", "Which database adapter should be selected?"),
        ("IMPLEMENTATION_DEPENDENCY", "Which PostgreSQL client library should the task use?"),
        ("IMPLEMENTATION_TRANSPORT", "Should the evaluator use HTTP or a Unix socket?"),
        ("IMPLEMENTATION_PACKAGING", "How should the artifact bundle be laid out?"),
        ("IMPLEMENTATION_RUNNER_AGGREGATION", "Which runner should aggregate shard results?"),
        ("IMPLEMENTATION_PERMISSIONS", "Which repository permission should the worker request?"),
        (
            "IMPLEMENTATION_VALIDATOR_ENVIRONMENT_TOOLING",
            "Which compiler should the validator environment install?",
        ),
        ("IMPLEMENTATION_TIMEOUT", "How long should the validation timeout be?"),
        ("IMPLEMENTATION_WORKFLOW", "Which workflow job should perform the retry?"),
    ],
)
def test_implementation_decision_categories_never_validate_as_contributor_input(
    decision_category: str,
    implementation_question: str,
) -> None:
    contract = contributor_blocker()
    contract["decision_category"] = decision_category
    basis = contract["blocker_basis"]
    assert isinstance(basis, dict)
    basis["proposal_gap_or_contradiction"] = implementation_question

    with pytest.raises(AgentResultError):
        parse_generation_result(generation_payload(status="BLOCKED", changed_paths=[], **contract))


def test_generation_rejects_internal_blockers_even_with_none_area_and_empty_basis() -> None:
    internal = {
        "blocker_kind": "INTERNAL",
        "decision_category": "IMPLEMENTATION_VALIDATOR_ENVIRONMENT_TOOLING",
        "contract_area": "NONE",
        "blocker_basis": empty_blocker_basis(),
        "public_blocker": "Automatic processing could not complete the required validation.",
    }
    with pytest.raises(AgentResultError):
        parse_generation_result(
            generation_payload(status="BLOCKED", changed_paths=[], **internal)
        )

    malformed = dict(internal, contract_area="COMPUTE_CONTRACT")
    with pytest.raises(AgentResultError):
        parse_generation_result(generation_payload(status="BLOCKED", changed_paths=[], **malformed))


def test_assumptions_reject_internal_blockers_even_with_none_area_and_empty_basis() -> None:
    internal = {
        "status": "BLOCKED",
        "confirmation_markdown": "",
        "blockers": ["Automatic processing could not complete repository research."],
        "blocker_kind": "INTERNAL",
        "decision_category": "IMPLEMENTATION_WORKFLOW",
        "contract_area": "NONE",
        "blocker_basis": empty_blocker_basis(),
        "public_blocker": "Automatic processing could not complete repository research.",
    }

    with pytest.raises(AgentResultError):
        parse_assumptions_result(assumptions_payload(**internal))


def test_schemas_expose_the_same_fixed_blocker_basis_shape() -> None:
    expected = {
        "proposal_gap_or_contradiction",
        "official_evidence_gap",
        "material_resolutions",
        "no_default_reason",
        "public_question",
        "decision_impact",
    }
    for prefix in ("automation/schemas", "automation/schemas/openai"):
        for name in ("assumptions", "generation", "review"):
            schema = json.loads((ROOT / prefix / f"{name}.schema.json").read_text())
            assert {
                "blocker_kind",
                "decision_category",
                "contract_area",
                "blocker_basis",
                "public_blocker",
            } <= set(
                schema["required"]
            )
            basis = schema["properties"]["blocker_basis"]
            assert set(basis["required"]) == expected
            assert set(basis["properties"]) == expected


def test_openai_output_schemas_avoid_unsupported_all_of_composition() -> None:
    for name in ("assumptions", "generation", "review"):
        schema = json.loads(
            (
                ROOT
                / "automation/schemas/openai"
                / f"{name}.schema.json"
            ).read_text(encoding="utf-8")
        )

        assert "allOf" not in schema


def test_openai_schemas_describe_the_cross_field_blocker_encoding() -> None:
    for name in ("assumptions", "generation", "review"):
        schema = json.loads(
            (ROOT / "automation/schemas/openai" / f"{name}.schema.json").read_text()
        )
        properties = schema["properties"]

        if name in {"assumptions", "generation"}:
            assert properties["blocker_kind"]["enum"] == ["NONE", "CONTRIBUTOR_INPUT"]
            assert "contributor blocker meeting the decision criteria" in properties["blocker_kind"][
                "description"
            ]
            assert "INTERNAL" not in properties["decision_category"]["enum"]
        else:
            assert "NONE, CONTRIBUTOR_INPUT, or INTERNAL" in properties[
                "blocker_kind"
            ]["description"]
            assert "implementation category for INTERNAL" in properties[
                "decision_category"
            ]["description"]
        assert "NONE unless blocker_kind is CONTRIBUTOR_INPUT" in properties[
            "contract_area"
        ]["description"]
        assert "empty unless blocker_kind is CONTRIBUTOR_INPUT" in properties[
            "blocker_basis"
        ]["description"]
        assert "distinct" in properties["blocker_basis"]["properties"][
            "material_resolutions"
        ]["description"]

    generation = json.loads(
        (ROOT / "automation/schemas/openai/generation.schema.json").read_text()
    )["properties"]
    assert "single-line" in generation["summary"]["description"]
    assert "same order" in generation["validation_commands"]["description"]
    assert "single-line" in generation["validation_commands"]["description"]
    assert "single-line" in generation["validation_results"]["items"]["properties"][
        "command"
    ]["description"]
    assert "exactly once" in generation["changed_paths"]["description"]


def test_controller_contract_is_the_single_contributor_gate_authority() -> None:
    controller = " ".join(
        (
            ROOT
            / ".agents/skills/harbor-task-agent/references/controller-contract.md"
        )
        .read_text(encoding="utf-8")
        .split()
    )
    for predicate in (
        "decision concerns the research question, baseline, evaluation/reward",
        "accepted proposal and eligible feedback do not already answer it",
        "At least two reasonable choices would produce materially different task contracts",
        "Choosing silently would create meaningful scientific or evaluation risk",
    ):
        assert predicate in controller

    for name in ("assumptions.md", "generate.md", "review.md", "correct.md"):
        prompt = " ".join(
            (ROOT / "automation/prompts" / name).read_text(encoding="utf-8").split()
        )
        assert "contributor-decision criteria" in prompt, name
        assert "do not restate or reinterpret it" in prompt, name
        assert "No documented default applies" not in prompt, name


def test_parser_enforces_exact_contributor_blocker_rendering() -> None:
    basis = contributor_blocker_basis()
    rendered = (
        f'{basis["public_question"]}\n\nImpact: {basis["decision_impact"]}'
    )
    contract = contributor_blocker()
    contract["public_blocker"] = rendered
    accepted = assumptions_payload(
        status="BLOCKED",
        confirmation_markdown="",
        blockers=[rendered],
        **contract,
    )
    assert parse_assumptions_result(accepted).public_blocker == rendered

    malformed = dict(accepted)
    malformed["public_blocker"] = rendered.replace("\n\nImpact: ", " Impact: ")
    malformed["blockers"] = [malformed["public_blocker"]]
    with pytest.raises(AgentResultError):
        parse_assumptions_result(malformed)


def test_assumptions_prompt_preserves_explicit_semantic_choices() -> None:
    prompt = " ".join(
        (ROOT / "automation/prompts/assumptions.md")
        .read_text(encoding="utf-8")
        .split()
    )
    assert "Preserve explicit accepted semantic choices" in prompt
    assert "skill's Stage 6 contributor-decision criteria" in prompt


def test_contributor_boundary_allows_material_risk_but_keeps_implementation_internal() -> None:
    controller_path = (
        ROOT / ".agents/skills/harbor-task-agent/references/controller-contract.md"
    )
    contributor_pairs = {
        "CONTRIBUTOR_RESEARCH_QUESTION": "RESEARCH_QUESTION",
        "CONTRIBUTOR_BASELINE": "BASELINE",
        "CONTRIBUTOR_EVALUATION_REWARD": "EVALUATION_REWARD",
        "CONTRIBUTOR_ACTION_SPACE": "ACTION_SPACE",
        "CONTRIBUTOR_DATA_BOUNDARY": "DATA_BOUNDARY",
        "CONTRIBUTOR_NETWORK_BOUNDARY": "NETWORK_BOUNDARY",
        "CONTRIBUTOR_COMPUTE_CONTRACT": "COMPUTE_CONTRACT",
    }
    implementation_categories = (
        "backend",
        "dependency",
        "transport",
        "packaging",
        "runner aggregation",
        "permissions",
        "validator environment/tooling",
        "timeout",
        "workflow",
    )

    folded = " ".join(controller_path.read_text(encoding="utf-8").split()).casefold()
    assert "at least two reasonable choices" in folded
    assert "materially different task contracts" in folded
    assert "choosing silently would create meaningful scientific or evaluation risk" in folded
    assert "use defaults for ordinary implementation details" in folded
    assert "official immutable evidence cannot determine the contributor's intent" in folded
    assert "ask one consolidated question" in folded
    for category in implementation_categories:
        assert category in folded, category

    assumptions = (
        ROOT / "automation/prompts/assumptions.md"
    ).read_text(encoding="utf-8")
    assert "No documented default applies" not in assumptions

    structured = " ".join(controller_path.read_text(encoding="utf-8").split())
    for category, area in contributor_pairs.items():
        assert category in structured
        assert area in structured
    assert "`no_default_reason`" in structured
    assert len(contributor_pairs) == 7


def test_inaccessible_material_and_credential_delivery_cannot_bypass_contributor_gate() -> None:
    paths = (
        ROOT / ".agents/skills/harbor-task-agent/SKILL.md",
        ROOT
        / ".agents/skills/harbor-task-agent/references/repository-research.md",
    )
    corpus = "\n".join(path.read_text(encoding="utf-8") for path in paths)
    unconditional_asks = {
        "inaccessible-facts": r"ask only for[^.\n]*inaccessible facts",
        "artifact-access": r"ask for access",
        "contributor-asset": r"ask for[^.\n]*contributor-provided[^.\n]*asset",
        "credential-delivery": r"ask for[^.\n]*contributor-approved delivery method",
    }

    for name, pattern in unconditional_asks.items():
        assert re.search(pattern, corpus, flags=re.IGNORECASE) is None, name

    skill = " ".join(paths[0].read_text(encoding="utf-8").split()).casefold()
    research = " ".join(paths[1].read_text(encoding="utf-8").split()).casefold()
    assert "inaccessible evidence or material is not a semantic result" in skill
    assert "fail the invocation without emitting an assumptions result" in skill
    for scenario in ("inaccessible private artifact", "private credentials"):
        start = research.index(scenario)
        context = research[start : start + 700]
        assert "stage 6 decision rules" in context, scenario


def _all_schema_validation_errors(name: str, payload: dict[str, object]) -> list[object]:
    schema = json.loads((ROOT / name).read_text(encoding="utf-8"))
    return list(Draft202012Validator(schema).iter_errors(payload))


def _schema_contract_payload(
    result: str, blocker: str
) -> tuple[str, dict[str, object]]:
    if result == "assumptions":
        payload = assumptions_payload()
        if blocker == "contributor":
            contract = contributor_blocker()
            payload.update(
                status="BLOCKED",
                confirmation_markdown="",
                blockers=[contract["public_blocker"]],
                **contract,
            )
        elif blocker == "internal":
            payload.update(
                status="BLOCKED",
                confirmation_markdown="",
                blockers=["Automatic processing could not determine the contract."],
                blocker_kind="INTERNAL",
                decision_category="IMPLEMENTATION_WORKFLOW",
                public_blocker="Automatic processing could not determine the contract.",
            )
    elif result == "generation":
        payload = generation_payload()
        if blocker == "contributor":
            payload.update(status="BLOCKED", changed_paths=[], **contributor_blocker())
        elif blocker == "internal":
            payload.update(
                status="BLOCKED",
                changed_paths=[],
                blocker_kind="INTERNAL",
                decision_category="IMPLEMENTATION_VALIDATOR_ENVIRONMENT_TOOLING",
                public_blocker="Automatic processing could not complete validation.",
            )
    else:
        payload = review_payload()
        if blocker == "contributor":
            payload.update(
                decision="BLOCKED",
                findings=[finding("BLOCKER")],
                **contributor_blocker(),
            )
        elif blocker == "internal":
            payload.update(
                decision="BLOCKED",
                findings=[finding("BLOCKER")],
                blocker_kind="INTERNAL",
                decision_category="IMPLEMENTATION_VALIDATOR_ENVIRONMENT_TOOLING",
                public_blocker="Automatic processing could not complete review.",
            )
    return f"automation/schemas/{result}.schema.json", payload


@pytest.mark.parametrize("schema_prefix", ["automation/schemas", "automation/schemas/openai"])
@pytest.mark.parametrize("result", ["assumptions", "generation", "review"])
@pytest.mark.parametrize("blocker", ["none", "contributor", "internal"])
def test_every_schema_accepts_each_valid_blocker_contract_combination(
    schema_prefix: str, result: str, blocker: str
) -> None:
    _, payload = _schema_contract_payload(result, blocker)
    errors = _all_schema_validation_errors(
        f"{schema_prefix}/{result}.schema.json", payload
    )

    if result in {"assumptions", "generation"} and blocker == "internal":
        assert errors
    else:
        assert errors == []


@pytest.mark.parametrize("result", ["assumptions", "generation", "review"])
@pytest.mark.parametrize(
    "mutation",
    [
        "contributor-empty-basis",
        "contributor-category-area-mismatch",
        "implementation-category-as-contributor",
        "none-populated-basis",
        "none-public-blocker",
        "internal-contributor-area",
        "status-or-decision-mismatch",
    ],
)
def test_internal_schema_and_parser_reject_cross_field_blocker_contract_mismatches(
    result: str, mutation: str
) -> None:
    _, payload = _schema_contract_payload(result, "contributor")
    if mutation == "contributor-empty-basis":
        payload["blocker_basis"] = empty_blocker_basis()
    elif mutation == "contributor-category-area-mismatch":
        payload["decision_category"] = "CONTRIBUTOR_BASELINE"
    elif mutation == "implementation-category-as-contributor":
        payload["decision_category"] = "IMPLEMENTATION_DEPENDENCY"
    elif mutation == "none-populated-basis":
        _, payload = _schema_contract_payload(result, "none")
        payload["blocker_basis"] = contributor_blocker_basis()
    elif mutation == "none-public-blocker":
        _, payload = _schema_contract_payload(result, "none")
        payload["public_blocker"] = "Unexpected contributor-facing text."
    elif mutation == "internal-contributor-area":
        _, payload = _schema_contract_payload(result, "internal")
        payload["contract_area"] = "COMPUTE_CONTRACT"
    elif result == "assumptions":
        payload["status"] = "READY"
    elif result == "generation":
        payload["status"] = "READY"
    else:
        payload["decision"] = "PASS"

    errors = _all_schema_validation_errors(
        f"automation/schemas/{result}.schema.json", payload
    )

    assert errors
    parser = {
        "assumptions": parse_assumptions_result,
        "generation": parse_generation_result,
        "review": parse_review_result,
    }[result]
    with pytest.raises(AgentResultError):
        parser(payload)


def test_parser_only_enforces_exact_rendering_and_duplicate_resolutions() -> None:
    _, duplicate_resolutions = _schema_contract_payload("generation", "contributor")
    basis = duplicate_resolutions["blocker_basis"]
    assert isinstance(basis, dict)
    basis["material_resolutions"] = ["Resolution A", "Resolution A"]
    assert _all_schema_validation_errors(
        "automation/schemas/openai/generation.schema.json", duplicate_resolutions
    ) == []
    with pytest.raises(AgentResultError):
        parse_generation_result(duplicate_resolutions)

    _, mismatched_rendering = _schema_contract_payload("generation", "contributor")
    mismatched_rendering["public_blocker"] = "Different public text?\n\nImpact: Different impact."
    assert _all_schema_validation_errors(
        "automation/schemas/openai/generation.schema.json", mismatched_rendering
    ) == []
    with pytest.raises(AgentResultError):
        parse_generation_result(mismatched_rendering)


def test_final_status_matrix_is_bounded_and_exact() -> None:
    assert derive_final_status(ReviewDecision.PASS, None, False) is FinalStatus.PASS
    assert (
        derive_final_status(
            ReviewDecision.CHANGES_REQUIRED,
            ReviewDecision.PASS,
            False,
        )
        is FinalStatus.PASS
    )
    assert (
        derive_final_status(
            ReviewDecision.CHANGES_REQUIRED,
            ReviewDecision.CHANGES_REQUIRED,
            True,
        )
        is FinalStatus.REVIEWED_WITH_FINAL_CORRECTIONS
    )
    assert (
        derive_final_status(ReviewDecision.BLOCKED, None, False)
        is FinalStatus.BLOCKED
    )
    assert (
        derive_final_status(
            ReviewDecision.CHANGES_REQUIRED,
            ReviewDecision.BLOCKED,
            False,
        )
        is FinalStatus.BLOCKED
    )
    invalid = [
        (ReviewDecision.PASS, ReviewDecision.PASS, False),
        (ReviewDecision.PASS, None, True),
        (ReviewDecision.BLOCKED, ReviewDecision.PASS, False),
        (ReviewDecision.CHANGES_REQUIRED, None, False),
        (ReviewDecision.CHANGES_REQUIRED, ReviewDecision.PASS, True),
        (ReviewDecision.CHANGES_REQUIRED, ReviewDecision.CHANGES_REQUIRED, False),
        (ReviewDecision.CHANGES_REQUIRED, ReviewDecision.BLOCKED, True),
    ]
    for initial, rereview, final_correction in invalid:
        with pytest.raises(ValueError):
            derive_final_status(initial, rereview, final_correction)


@pytest.mark.parametrize(
    ("parser", "payload"),
    [
        (parse_assumptions_result, assumptions_payload(extra="no")),
        (parse_generation_result, generation_payload(extra="no")),
        (parse_review_result, review_payload(extra="no")),
        (
            parse_generation_result,
            generation_payload(
                validation_results=[
                    {
                        "command": "validate",
                        "outcome": "PASS",
                        "details": "ok",
                        "nested_extra": "no",
                    }
                ],
                validation_commands=["validate"],
            ),
        ),
        (
            parse_review_result,
            review_payload(findings=[finding() | {"nested_extra": "no"}]),
        ),
    ],
)
def test_parsers_reject_unknown_top_level_and_nested_keys(parser, payload) -> None:
    with pytest.raises(AgentResultError):
        parser(payload)


def test_json_decoder_rejects_duplicate_keys_and_malformed_json() -> None:
    duplicate = '{"mode":"ASSUMPTION_REVIEW","mode":"ASSUMPTION_REVIEW"}'
    with pytest.raises(AgentResultError):
        parse_assumptions_result(duplicate)
    with pytest.raises(AgentResultError):
        parse_review_result('{"review_pass":')
    with pytest.raises(AgentResultError):
        parse_generation_result(b"\xff")


@pytest.mark.parametrize("bad_count", [-1, 3, True, False, 1.0, "1"])
def test_generation_rejects_out_of_range_or_non_integer_correction_counts(
    bad_count: object,
) -> None:
    with pytest.raises(AgentResultError):
        parse_generation_result(generation_payload(correction_count=bad_count))


def test_generation_binds_the_declared_correction_round() -> None:
    assert (
        parse_generation_result(
            generation_payload(correction_count=1), expected_correction_count=1
        ).correction_count
        == 1
    )
    assert (
        parse_generation_result(
            generation_payload(correction_count=2), expected_correction_count=2
        ).correction_count
        == 2
    )
    with pytest.raises(AgentResultError):
        parse_generation_result(
            generation_payload(correction_count=1), expected_correction_count=2
        )
    with pytest.raises(AgentResultError):
        parse_generation_result(
            generation_payload(correction_count=2), expected_correction_count=True
        )


def test_review_pass_is_bound_to_the_allowed_review_round() -> None:
    rereview = review_payload(review_pass="RE-REVIEW")
    assert (
        parse_review_result(
            rereview,
            expected_pass=ReviewPass.RE_REVIEW,
            expected_correction_count=1,
        ).review_pass
        is ReviewPass.RE_REVIEW
    )
    with pytest.raises(AgentResultError):
        parse_review_result(rereview, expected_correction_count=0)
    with pytest.raises(AgentResultError):
        parse_review_result(review_payload(), expected_correction_count=1)
    with pytest.raises(AgentResultError):
        parse_review_result(rereview, expected_pass=ReviewPass.INITIAL)


@pytest.mark.parametrize(
    "slug",
    [
        "",
        "Metric-Tuning",
        "metric_tuning",
        "metric--tuning",
        ".hidden",
        "../escape",
        "nested/task",
        "nested\\task",
        "-leading",
        "trailing-",
        "a" * 64,
    ],
)
def test_generation_rejects_unsafe_or_noncanonical_slugs(slug: str) -> None:
    with pytest.raises(AgentResultError):
        parse_generation_result(generation_payload(slug=slug))


@pytest.mark.parametrize(
    "path",
    [
        "/metric-tuning/task.toml",
        "../metric-tuning/task.toml",
        "metric-tuning/../escape",
        "metric-tuning\\task.toml",
        "metric-tuning//task.toml",
        "agent-workspace/output/metric-tuning/task.toml",
        "other/task.toml",
        "metric-tuning/.",
        "metric-tuning",
    ],
)
def test_generation_rejects_changed_paths_outside_the_exact_slug(path: str) -> None:
    with pytest.raises(AgentResultError):
        parse_generation_result(generation_payload(changed_paths=[path]))


def test_generation_model_contract_matches_trusted_path_and_compiler_handoff() -> None:
    schema = json.loads(
        (
            ROOT / "automation/schemas/openai/generation.schema.json"
        ).read_text(encoding="utf-8")
    )
    changed_paths = schema["properties"]["changed_paths"]
    description = changed_paths["description"] + " " + changed_paths["items"]["description"]
    assert "output-root-relative" in description
    assert "<slug>/" in description
    assert "absolute" in description

    for name in ("generate.md", "correct.md"):
        prompt = (ROOT / "automation/prompts" / name).read_text(encoding="utf-8")
        assert "output-root-relative" in prompt
        assert "`<slug>/`" in prompt
        assert "public-evidence/RSI-Harness" in prompt
        assert "static/compiler" in prompt


def test_correction_prompt_reports_only_the_final_repeated_validation() -> None:
    prompt = (ROOT / "automation/prompts/correct.md").read_text(encoding="utf-8")
    normalized = " ".join(prompt.split())

    assert "report only the final invocation" in normalized
    assert "summarize the earlier invocation" in normalized
    assert "Do not repeat the same command" in normalized


def test_correction_prompt_cannot_reclassify_assigned_implementation_findings() -> None:
    prompt = (ROOT / "automation/prompts/correct.md").read_text(encoding="utf-8")
    normalized = " ".join(prompt.split())

    assert "Every assigned `CHANGES_REQUIRED` finding is generator-owned" in normalized
    assert "without reclassifying it as contributor input" in normalized
    assert "newly discovered ambiguity in the bound scientific contract" in normalized
    assert "Resolve ordinary implementation choices automatically" in normalized
    assert "INTERNAL" in normalized

    generation = " ".join(
        (ROOT / "automation/prompts/generate.md").read_text(encoding="utf-8").split()
    )
    assert "Ordinary implementation issues remain Agent-owned" in generation


def test_generation_accepts_static_only_ready_pending_trusted_compiler() -> None:
    command = "python3 validate_task.py output/metric-tuning"
    result = parse_generation_result(
        generation_payload(
            validation_commands=[command],
            validation_results=[
                {
                    "command": command,
                    "outcome": "PASS",
                    "details": "Static validation passed.",
                }
            ],
            warning_dispositions=[
                {
                    "warning": "Pinned Harness compiler validation is pending.",
                    "disposition": "ACCEPTED",
                    "evidence": "The trusted controller runs it immediately after handoff.",
                }
            ],
        )
    )

    assert result.status is GenerationStatus.READY


def test_generation_requires_unique_validation_commands_and_matching_results() -> None:
    with pytest.raises(AgentResultError):
        parse_generation_result(
            generation_payload(validation_commands=["validate", "validate"])
        )
    with pytest.raises(AgentResultError):
        parse_generation_result(
            generation_payload(
                validation_commands=["validate"],
                validation_results=[
                    {"command": "different", "outcome": "PASS", "details": "ok"}
                ],
            )
        )
    with pytest.raises(AgentResultError):
        parse_generation_result(
            generation_payload(
                warning_dispositions=[
                    {
                        "warning": "unresolved",
                        "disposition": "BLOCKED",
                        "evidence": "Needs a contributor-owned fact.",
                    }
                ]
            )
        )


def test_blocked_generation_accepts_incomplete_validation_and_rejects_no_blocker() -> None:
    blocked = generation_payload(
        status="BLOCKED",
        **contributor_blocker(),
        changed_paths=[],
        validation_results=[
            {
                "command": generation_payload()["validation_commands"][0],  # type: ignore[index]
                "outcome": "NOT_RUN",
                "details": "Required official evidence was unavailable.",
            }
        ],
    )
    assert parse_generation_result(blocked).status is GenerationStatus.BLOCKED

    with pytest.raises(AgentResultError):
        parse_generation_result(generation_payload(status="BLOCKED"))

    with pytest.raises(AgentResultError):
        parse_generation_result({**blocked, "public_blocker": ""})


def test_generation_accepts_scientific_contract_gap_after_static_validation_passes() -> None:
    command = "python3 validate_task.py output/tmax-rl-mechanics"
    blocked = generation_payload(
        slug="tmax-rl-mechanics",
        status="BLOCKED",
        **contributor_blocker(),
        validation_commands=[command],
        validation_results=[
            {
                "command": command,
                "outcome": "PASS",
                "details": "Static validation and compiler validation passed.",
            }
        ],
        warning_dispositions=[
            {
                "warning": "ROOT_WORKDIR_COST",
                "disposition": "ACCEPTED",
                "evidence": "The contributor accepted shared full-root state.",
            }
        ],
        correction_count=2,
        changed_paths=[],
    )

    parsed = parse_generation_result(blocked, expected_correction_count=2)

    assert parsed.status is GenerationStatus.BLOCKED
    assert parsed.blocker_kind.value == "CONTRIBUTOR_INPUT"
    assert parsed.public_blocker == blocked["public_blocker"]


def test_generation_accepts_contributor_questions_and_rejects_internal_failures() -> None:
    base = generation_payload(
        status="BLOCKED",
        blocker_kind="INTERNAL",
        decision_category="IMPLEMENTATION_TRANSPORT",
        changed_paths=[],
        validation_results=[
            {
                "command": generation_payload()["validation_commands"][0],  # type: ignore[index]
                "outcome": "NOT_RUN",
                "details": "Generation could not continue.",
            }
        ],
    )
    contributor = {
        **base,
        **contributor_blocker(),
    }
    internal = {
        **base,
        "blocker_kind": "INTERNAL",
        "public_blocker": (
            "Automatic repair could not reconcile the evaluator transport with the "
            "confirmed offline execution boundary."
        ),
    }

    parsed_contributor = parse_generation_result(contributor)
    assert parsed_contributor.blocker_kind.value == "CONTRIBUTOR_INPUT"
    assert parsed_contributor.public_blocker == contributor["public_blocker"]
    with pytest.raises(AgentResultError):
        parse_generation_result(internal)


@pytest.mark.parametrize("schema_prefix", ["automation/schemas", "automation/schemas/openai"])
def test_generation_contract_rejects_agent_owned_internal_terminal_results(
    schema_prefix: str,
) -> None:
    _, internal = _schema_contract_payload("generation", "internal")

    assert _all_schema_validation_errors(
        f"{schema_prefix}/generation.schema.json", internal
    )
    with pytest.raises(AgentResultError):
        parse_generation_result(internal)


def test_review_blockers_distinguish_contributor_questions_from_internal_failures() -> None:
    base = review_payload(
        decision="BLOCKED",
        blocker_kind="INTERNAL",
        decision_category="IMPLEMENTATION_TRANSPORT",
        findings=[finding("BLOCKER")],
    )
    contributor = {
        **base,
        **contributor_blocker(),
    }
    internal = {
        **base,
        "blocker_kind": "INTERNAL",
        "public_blocker": (
            "Independent review could not verify a compatible evaluator transport "
            "within the automatic repair budget."
        ),
    }

    parsed_contributor = parse_review_result(contributor)
    parsed_internal = parse_review_result(internal)
    assert parsed_contributor.blocker_kind.value == "CONTRIBUTOR_INPUT"
    assert parsed_contributor.public_blocker == contributor["public_blocker"]
    assert parsed_internal.blocker_kind.value == "INTERNAL"
    assert parsed_internal.public_blocker == internal["public_blocker"]

    with pytest.raises(AgentResultError):
        parse_review_result({**internal, "public_blocker": ""})


def test_readme_reserves_discussion_task_answers_for_contributor_questions() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")

    assert "/task <implementation guidance>" not in readme
    assert "Agent-owned implementation work never requests contributor" in readme
    assert "manual workflow dispatch" not in readme


@pytest.mark.parametrize("severity", ["BLOCKER", "MAJOR"])
def test_pass_is_impossible_with_a_material_finding(severity: str) -> None:
    with pytest.raises(AgentResultError):
        parse_review_result(review_payload(findings=[finding(severity)]))


def test_review_decision_and_findings_have_exact_cross_field_meaning() -> None:
    changes = review_payload(
        decision="CHANGES_REQUIRED",
        findings=[finding("MAJOR"), finding("MINOR")],
    )
    assert parse_review_result(changes).decision is ReviewDecision.CHANGES_REQUIRED
    with pytest.raises(AgentResultError):
        parse_review_result(review_payload(decision="CHANGES_REQUIRED", findings=[finding()]))
    blocked = review_payload(
        decision="BLOCKED",
        blocker_kind="INTERNAL",
        decision_category="IMPLEMENTATION_VALIDATOR_ENVIRONMENT_TOOLING",
        public_blocker=(
            "Independent review could not verify the required immutable evidence."
        ),
        findings=[finding("BLOCKER")],
    )
    assert parse_review_result(blocked).decision is ReviewDecision.BLOCKED
    with pytest.raises(AgentResultError):
        parse_review_result(
            review_payload(
                decision="BLOCKED",
                blocker_kind="INTERNAL",
                decision_category="IMPLEMENTATION_VALIDATOR_ENVIRONMENT_TOOLING",
                findings=[],
            )
        )


def test_internal_review_blocker_is_routed_to_the_existing_correction_rounds() -> None:
    internal = parse_review_result(
        review_payload(
            decision="BLOCKED",
            blocker_kind="INTERNAL",
            decision_category="IMPLEMENTATION_WORKFLOW",
            public_blocker=(
                "The generated task must stage its immutable evidence manifest."
            ),
            findings=[finding("BLOCKER")],
        )
    )
    contributor = parse_review_result(
        review_payload(
            decision="BLOCKED",
            findings=[finding("BLOCKER")],
            **contributor_blocker(),
        )
    )

    assert (
        effective_review_decision(internal)
        is ReviewDecision.CHANGES_REQUIRED
    )
    assert (
        effective_review_decision(contributor)
        is ReviewDecision.BLOCKED
    )


def test_assumption_review_never_reports_stage_one_to_six_task_writes() -> None:
    with pytest.raises(AgentResultError):
        parse_assumptions_result(assumptions_payload(task_files_written=True))
    with pytest.raises(AgentResultError):
        parse_assumptions_result(assumptions_payload(task_files_written=0))


def test_assumption_status_is_consistent_with_blockers() -> None:
    with pytest.raises(AgentResultError):
        parse_assumptions_result(assumptions_payload(blockers=["Missing unit."]))

    contract = contributor_blocker()
    blocked = assumptions_payload(
        status="BLOCKED",
        confirmation_markdown="",
        blockers=[contract["public_blocker"]],
        **contract,
    )
    result = parse_assumptions_result(blocked)
    assert result.status is AssumptionsStatus.BLOCKED

    with pytest.raises(AgentResultError):
        parse_assumptions_result(
            assumptions_payload(
                status="BLOCKED",
                confirmation_markdown="",
                blockers=[
                    "Which exact contributor-owned metric should be used?",
                    "Which contributor-owned data boundary should apply?",
                ],
                **contract,
            )
        )

    with pytest.raises(AgentResultError):
        parse_assumptions_result(
            assumptions_payload(
                status="BLOCKED", confirmation_markdown="", blockers=[], **contract
            )
        )


@pytest.mark.parametrize(
    ("parser", "payload"),
    [
        (
            parse_assumptions_result,
            assumptions_payload(evidence_markdown=""),
        ),
        (
            parse_assumptions_result,
            assumptions_payload(assumptions_markdown="bad\x00text"),
        ),
        (
            parse_assumptions_result,
            assumptions_payload(evidence_markdown="x" * (MAX_MARKDOWN_CHARS + 1)),
        ),
        (
            parse_generation_result,
            generation_payload(summary=""),
        ),
        (
            parse_generation_result,
            generation_payload(summary="x" * (MAX_TEXT_CHARS + 1)),
        ),
        (
            parse_review_result,
            review_payload(checks_rerun=["bad\x00text"]),
        ),
    ],
)
def test_parsers_reject_empty_oversized_and_malformed_strings(parser, payload) -> None:
    with pytest.raises(AgentResultError):
        parser(payload)


def test_schemas_are_exact_objects_and_config_enables_only_live_web_search() -> None:
    schema_names = (
        "assumptions.schema.json",
        "generation.schema.json",
        "review.schema.json",
    )
    for name in schema_names:
        schema = json.loads((ROOT / "automation/schemas" / name).read_text(encoding="utf-8"))
        pending = [schema]
        while pending:
            node = pending.pop()
            if isinstance(node, dict):
                if node.get("type") == "object" and (
                    "required" in node or "additionalProperties" in node
                ):
                    assert node.get("additionalProperties") is False
                pending.extend(node.values())
            elif isinstance(node, list):
                pending.extend(node)

    config = tomllib.loads(
        (ROOT / "automation/codex-home/config.toml").read_text(encoding="utf-8")
    )
    assert config["web_search"] == "live"
    assert set(config) == {"web_search", "permissions"}


@pytest.mark.parametrize(
    ("schema_name", "parser", "payload"),
    [
        (
            "assumptions.schema.json",
            parse_assumptions_result,
            assumptions_payload(evidence_markdown=" \t\n"),
        ),
        (
            "assumptions.schema.json",
            parse_assumptions_result,
            assumptions_payload(assumptions_markdown="control\x00value"),
        ),
        (
            "assumptions.schema.json",
            parse_assumptions_result,
            assumptions_payload(assumptions_markdown="control\u007fvalue"),
        ),
        (
            "generation.schema.json",
            parse_generation_result,
            generation_payload(summary="multiline\nsummary"),
        ),
        (
            "generation.schema.json",
            parse_generation_result,
            generation_payload(
                validation_commands=["validate\nagain"],
                validation_results=[
                    {
                        "command": "validate\nagain",
                        "outcome": "PASS",
                        "details": "passed",
                    }
                ],
            ),
        ),
        (
            "generation.schema.json",
            parse_generation_result,
            generation_payload(changed_paths=["metric-tuning/../escape"]),
        ),
        (
            "generation.schema.json",
            parse_generation_result,
            generation_payload(changed_paths=["metric-tuning/bad\tname"]),
        ),
        (
            "generation.schema.json",
            parse_generation_result,
            generation_payload(changed_paths=["metric-tuning/bad\u0085name"]),
        ),
        (
            "review.schema.json",
            parse_review_result,
            review_payload(checks_rerun=[" \t\n"]),
        ),
        (
            "review.schema.json",
            parse_review_result,
            review_payload(findings=[finding() | {"requirement": "bad\x00value"}]),
        ),
    ],
)
def test_schema_and_parser_reject_the_same_lexically_invalid_values(
    schema_name: str,
    parser,
    payload: dict[str, object],
) -> None:
    assert schema_accepts(schema_name, payload) is False
    with pytest.raises(AgentResultError):
        parser(payload)


def test_generation_slug_schema_requires_a_true_end_of_string() -> None:
    payload = generation_payload(slug="metric-tuning\n")
    if schema_accepts("generation.schema.json", payload):
        pytest.fail("the generation schema accepted a newline-terminated slug", pytrace=False)
    with pytest.raises(AgentResultError):
        parse_generation_result(payload)


@pytest.mark.parametrize(
    ("schema_name", "parser", "payload"),
    [
        (
            "assumptions.schema.json",
            parse_assumptions_result,
            assumptions_payload(confirmation_markdown="bad\ud800text"),
        ),
        (
            "assumptions.schema.json",
            parse_assumptions_result,
            assumptions_payload(evidence_markdown="bad\ud800text"),
        ),
        (
            "assumptions.schema.json",
            parse_assumptions_result,
            assumptions_payload(assumptions_markdown="bad\ud800text"),
        ),
        (
            "assumptions.schema.json",
            parse_assumptions_result,
            assumptions_payload(blockers=["bad\ud800text"]),
        ),
        (
            "generation.schema.json",
            parse_generation_result,
            generation_payload(summary="bad\ud800text"),
        ),
        (
            "generation.schema.json",
            parse_generation_result,
            generation_payload(
                validation_commands=["bad\ud800command"],
                validation_results=[
                    {
                        "command": "bad\ud800command",
                        "outcome": "PASS",
                        "details": "passed",
                    }
                ],
            ),
        ),
        (
            "generation.schema.json",
            parse_generation_result,
            generation_payload(
                validation_results=[
                    {
                        "command": generation_payload()["validation_commands"][0],  # type: ignore[index]
                        "outcome": "PASS",
                        "details": "bad\ud800text",
                    }
                ]
            ),
        ),
        (
            "generation.schema.json",
            parse_generation_result,
            generation_payload(
                warning_dispositions=[
                    {
                        "warning": "bad\ud800text",
                        "disposition": "ACCEPTED",
                        "evidence": "evidence",
                    }
                ]
            ),
        ),
        (
            "generation.schema.json",
            parse_generation_result,
            generation_payload(
                warning_dispositions=[
                    {
                        "warning": "warning",
                        "disposition": "ACCEPTED",
                        "evidence": "bad\ud800text",
                    }
                ]
            ),
        ),
        (
            "generation.schema.json",
            parse_generation_result,
            generation_payload(changed_paths=["metric-tuning/bad\ud800name"]),
        ),
        (
            "review.schema.json",
            parse_review_result,
            review_payload(findings=[finding() | {"evidence": "bad\ud800text"}]),
        ),
        (
            "review.schema.json",
            parse_review_result,
            review_payload(findings=[finding() | {"requirement": "bad\ud800text"}]),
        ),
        (
            "review.schema.json",
            parse_review_result,
            review_payload(
                findings=[finding() | {"required_correction": "bad\ud800text"}]
            ),
        ),
        (
            "review.schema.json",
            parse_review_result,
            review_payload(checks_rerun=["bad\ud800text"]),
        ),
        (
            "review.schema.json",
            parse_review_result,
            review_payload(residual_risks=["bad\ud800text"]),
        ),
    ],
    ids=(
        "assumptions-confirmation",
        "assumptions-evidence",
        "assumptions-assumptions",
        "assumptions-blocker",
        "generation-summary",
        "generation-command",
        "generation-details",
        "generation-warning",
        "generation-evidence",
        "generation-path",
        "review-evidence",
        "review-requirement",
        "review-correction",
        "review-check",
        "review-risk",
    ),
)
def test_schema_and_parser_reject_unpaired_high_surrogates_in_every_text_field(
    schema_name: str,
    parser,
    payload: dict[str, object],
) -> None:
    if schema_accepts(schema_name, payload):
        pytest.fail("a schema accepted an unpaired high surrogate", pytrace=False)
    with pytest.raises(AgentResultError):
        parser(payload)


@pytest.mark.parametrize(
    ("schema_name", "parser", "payload"),
    [
        (
            "assumptions.schema.json",
            parse_assumptions_result,
            assumptions_payload(evidence_markdown="bad\udffftext"),
        ),
        (
            "generation.schema.json",
            parse_generation_result,
            generation_payload(summary="bad\udffftext"),
        ),
        (
            "review.schema.json",
            parse_review_result,
            review_payload(checks_rerun=["bad\udffftext"]),
        ),
    ],
    ids=("assumptions", "generation", "review"),
)
def test_schema_and_parser_reject_the_low_surrogate_endpoint(
    schema_name: str,
    parser,
    payload: dict[str, object],
) -> None:
    if schema_accepts(schema_name, payload):
        pytest.fail("a schema accepted an unpaired low surrogate", pytrace=False)
    with pytest.raises(AgentResultError):
        parser(payload)


def test_schema_integer_semantics_are_documented_but_parser_stays_strict() -> None:
    payload = generation_payload(correction_count=1.0)
    assert schema_accepts("generation.schema.json", payload) is True
    with pytest.raises(AgentResultError):
        parse_generation_result(payload)


@pytest.mark.parametrize("count", [0, 1, 2])
@pytest.mark.parametrize("outcome", ["PASS", "FAIL", "NOT_RUN"])
def test_recovery_reconciles_redundant_command_typo_without_hiding_results(count, outcome):
    payload = generation_payload(correction_count=count)
    payload["validation_commands"][0] = "PYTHONDONTWRITECODE=1 python3 validator.py"
    payload["validation_results"][0]["outcome"] = outcome
    original = json.dumps(payload, sort_keys=True)

    normalized, result, diagnostic = recover_generation_result(
        payload, expected_correction_count=count,
    )

    assert diagnostic == "validation commands and results do not match"
    assert normalized["validation_commands"] == [payload["validation_results"][0]["command"]]
    assert normalized["validation_results"] == payload["validation_results"]
    assert result.validation_results[0].outcome.value == outcome
    assert json.dumps(payload, sort_keys=True) == original
    if outcome != "PASS":
        with pytest.raises(AgentResultError):
            parse_generation_result(normalized)


def test_recovery_does_not_drop_a_validation_command_without_a_result():
    payload = generation_payload()
    payload["validation_commands"].append("python3 extra_check.py")
    with pytest.raises(AgentResultError, match="commands and results do not match"):
        recover_generation_result(payload, expected_correction_count=0)


def test_recovery_does_not_normalize_duplicate_validation_results():
    payload = generation_payload()
    payload["validation_commands"].append("python3 extra_check.py")
    payload["validation_results"].append(dict(payload["validation_results"][0]))
    with pytest.raises(AgentResultError):
        recover_generation_result(payload, expected_correction_count=0)


@pytest.mark.parametrize(
    ("schema_name", "parser", "payload"),
    [
        ("assumptions.schema.json", parse_assumptions_result, assumptions_payload()),
        ("generation.schema.json", parse_generation_result, generation_payload()),
        ("review.schema.json", parse_review_result, review_payload()),
    ],
)
def test_schema_and_parser_accept_the_same_lexically_valid_values(
    schema_name: str,
    parser,
    payload: dict[str, object],
) -> None:
    assert schema_accepts(schema_name, payload) is True
    parser(payload)


def test_operational_assumption_failure_is_schema_valid_but_never_ready():
    from automation.discussion_task.agent_results import AgentInvocationFailure
    payload = assumptions_payload(status="FAILED", confirmation_markdown="")
    for name in ("assumptions", "openai/assumptions"):
        schema = json.loads((ROOT / f"automation/schemas/{name}.schema.json").read_text())
        Draft202012Validator(schema).validate(payload)
    with pytest.raises(AgentInvocationFailure):
        parse_assumptions_result(payload)


@pytest.mark.parametrize("changes", [
    {"confirmation_markdown": "Proceed"},
    {"blockers": ["Please change the science"]},
    {"task_files_written": True},
    contributor_blocker(),
])
def test_operational_failure_cannot_carry_scientific_decisions(changes):
    from automation.discussion_task.agent_results import AgentInvocationFailure
    payload = assumptions_payload(status="FAILED", confirmation_markdown="")
    payload.update(changes)
    with pytest.raises(AgentResultError) as exc:
        parse_assumptions_result(payload)
    assert not isinstance(exc.value, AgentInvocationFailure)
