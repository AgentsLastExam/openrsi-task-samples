import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).parent.parent
PROPOSAL_AGENT = ROOT / ".agents/skills/proposal-agent"
TEMPLATE = PROPOSAL_AGENT / "references/proposal-template.md"
SKILL = PROPOSAL_AGENT / "SKILL.md"
RESEARCH = PROPOSAL_AGENT / "references/repository-research.md"
RUBRIC = PROPOSAL_AGENT / "references/task-proposal-rubric.md"
DISCUSSION_LIFECYCLE = PROPOSAL_AGENT / "references/discussion-lifecycle.md"
SESSION_HELPER = PROPOSAL_AGENT / "scripts/proposal_session.py"


class ProposalAgentContract(unittest.TestCase):
    def test_discussion_lifecycle_is_a_stage_loaded_reference(self) -> None:
        skill = SKILL.read_text(encoding="utf-8")

        self.assertIn(
            "[references/discussion-lifecycle.md](references/discussion-lifecycle.md)",
            skill,
        )

    def test_discussion_lifecycle_hands_off_to_task_execution_after_upload(self) -> None:
        lifecycle = DISCUSSION_LIFECYCLE.read_text(encoding="utf-8")

        self.assertIn("compute resources declared by the task", lifecycle)
        self.assertIn("follow its README", lifecycle)
        self.assertIn("validate and run the task", lifecycle)
        self.assertIn("push the completed experiment trajectory", lifecycle)

    def test_discussion_lifecycle_serializes_edits_and_task_replies(self) -> None:
        lifecycle = DISCUSSION_LIFECYCLE.read_text(encoding="utf-8")

        self.assertIn("one Discussion mutation at a time", lifecycle)
        self.assertIn("wait until `discussion status` reports", lifecycle)
        self.assertIn("use exactly one path", lifecycle)
        self.assertIn("do not autonomously retry", lifecycle)

    def test_proposal_contract_collects_contributor_full_name(self) -> None:
        template = TEMPLATE.read_text(encoding="utf-8")
        skill = SKILL.read_text(encoding="utf-8")

        self.assertIn("| Contributor | Full name |", template)
        self.assertIn("contributor's full name", skill.lower())

    def test_proposal_contract_collects_contributor_email_without_guessing(self) -> None:
        template = TEMPLATE.read_text(encoding="utf-8").lower()
        skill = SKILL.read_text(encoding="utf-8").lower()

        self.assertIn("| contributor | email |", template)
        self.assertIn("contributor-provided email", template)
        self.assertIn("contributor's email", skill)
        self.assertIn("never infer", skill)

    def test_proposal_contract_uses_the_clean_hidden_judge_model(self) -> None:
        skill = " ".join(SKILL.read_text(encoding="utf-8").lower().split())
        rubric = " ".join(RUBRIC.read_text(encoding="utf-8").lower().split())

        self.assertIn("rubric's current execution model", skill)
        self.assertIn("everything it needs live in workdir", skill)
        self.assertIn("future harness capability", skill)
        self.assertIn("started from the clean task image, not from work", rubric)
        self.assertIn("judge-only", rubric)
        self.assertIn("candidate-controlled", rubric)
        self.assertNotIn("base/work/judge", skill + rubric)
        self.assertNotIn("clean-base", skill + rubric)

    def test_proposal_contract_admits_managed_sandboxes_but_not_agent_judging(
        self,
    ) -> None:
        research = " ".join(RESEARCH.read_text(encoding="utf-8").lower().split())
        rubric = " ".join(RUBRIC.read_text(encoding="utf-8").lower().split())

        for source in (research, rubric):
            self.assertIn("managed-sandbox grant", source)
            self.assertIn("cpu-only child containers on local docker", source)
            self.assertIn("docker socket", source)
        self.assertIn(
            "judge never calls the run's agent or its model endpoint", rubric
        )
        self.assertIn("fixed scoring service declared in the fixed evaluation", rubric)
        self.assertNotIn("llm-judged", rubric)

    def test_proposal_contract_closes_default_downstream_choices(self) -> None:
        skill = " ".join(SKILL.read_text(encoding="utf-8").lower().split())

        for required_default in (
            "candidate-producing compute runs in work by default",
            "solution materializes the traceable baseline without training or evaluation",
            "candidate-only evaluation by default",
            "default web-search access to disabled",
            "without a separate assumption confirmation",
        ):
            self.assertIn(required_default, skill)

    def test_proposal_contract_closes_budget_and_failure_semantics(self) -> None:
        template = TEMPLATE.read_text(encoding="utf-8").lower()
        skill = SKILL.read_text(encoding="utf-8").lower()

        self.assertIn("replacement", skill)
        self.assertIn("resampling", skill)
        self.assertIn("candidate-invalid", skill)
        self.assertIn("unscored", template)

    def test_proposal_contract_verifies_fixed_workload_cardinality(self) -> None:
        skill = " ".join(SKILL.read_text(encoding="utf-8").lower().split())
        rubric = " ".join(RUBRIC.read_text(encoding="utf-8").lower().split())

        for source in (skill, rubric):
            self.assertIn("eligible distinct examples", source)
            self.assertIn("filtering, deduplication, and few-shot exclusions", source)
            self.assertIn("explicit fallback", source)

    def test_proposal_contract_separates_materializable_baseline_and_new_control(self) -> None:
        skill = " ".join(SKILL.read_text(encoding="utf-8").lower().split())
        rubric = " ".join(RUBRIC.read_text(encoding="utf-8").lower().split())

        for source in (skill, rubric):
            self.assertIn("solution-materializable reference baseline", source)
            self.assertIn("newly trained matched control", source)
            self.assertIn("work-produced control trial", source)
            self.assertIn("task-construction prerequisite", source)

    def test_round_six_checks_cross_field_generation_consistency(self) -> None:
        skill = " ".join(SKILL.read_text(encoding="utf-8").lower().split())
        rubric = " ".join(RUBRIC.read_text(encoding="utf-8").lower().split())

        for source in (skill, rubric):
            self.assertIn("cross-field consistency", source)
            self.assertIn("evaluation counts", source)
            self.assertIn("source cardinality", source)

    def test_proposal_contract_separates_work_and_judge_compute_estimates(self) -> None:
        skill = " ".join(SKILL.read_text(encoding="utf-8").lower().split())
        template = " ".join(TEMPLATE.read_text(encoding="utf-8").lower().split())
        rubric = " ".join(RUBRIC.read_text(encoding="utf-8").lower().split())

        for source in (skill, template, rubric):
            self.assertIn("work candidate production", source)
            self.assertIn("judge evaluation", source)
            self.assertIn("peak", source)
            self.assertIn("wall time", source)

    def test_proposal_contract_classifies_attributable_candidate_runtime_failures(
        self,
    ) -> None:
        skill = " ".join(SKILL.read_text(encoding="utf-8").lower().split())
        template = " ".join(TEMPLATE.read_text(encoding="utf-8").lower().split())
        rubric = " ".join(RUBRIC.read_text(encoding="utf-8").lower().split())

        for source in (skill, template, rubric):
            self.assertIn("compile failure", source)
            self.assertIn("illegal memory access", source)
            self.assertIn("candidate process crash", source)
            self.assertIn("attributable", source)

    def test_proposal_contract_supports_justified_fixed_protocol_retraining(
        self,
    ) -> None:
        template = TEMPLATE.read_text(encoding="utf-8").lower()
        skill = SKILL.read_text(encoding="utf-8").lower()
        rubric = RUBRIC.read_text(encoding="utf-8").lower()

        for source in (skill, rubric):
            body = " ".join(source.split())
            self.assertIn("prefer direct evaluation", body)
            self.assertIn("evaluation-time retraining under a fixed protocol", body)
            self.assertIn("why direct evaluation cannot answer", body)
            self.assertIn("evaluator-owned source code", body)
            self.assertIn("run budget", body)
            self.assertIn("metric capture", body)
            self.assertIn("matched baseline/candidate execution", body)
            self.assertTrue("retry" in body or "retries" in body)
            self.assertIn("candidate-failure", body)
            self.assertIn("fabricated outputs", body)

        self.assertIn("configuration or manifest", template)
        self.assertIn("retraining justification", template)
        self.assertIn("fixed evaluation execution contract", template)

    def test_proposal_contract_rejects_ineligible_lanes_without_requiring_h100(self) -> None:
        onboarding = (PROPOSAL_AGENT / "references/onboarding.md").read_text(
            encoding="utf-8"
        ).lower()
        skill = SKILL.read_text(encoding="utf-8").lower()
        rubric = RUBRIC.read_text(encoding="utf-8").lower()

        self.assertIn("single physical node", onboarding)
        self.assertIn("at most 8 gpus", onboarding)
        self.assertIn("h100 is the budgeting reference", onboarding)
        self.assertIn("compatible a100, b100, or other gpus", onboarding)
        self.assertIn("do not generate a proposal", skill)
        self.assertIn("multi-node", skill)
        for source in (onboarding, skill, rubric):
            self.assertNotIn("h100-equivalent", source)

    def test_onboarding_is_complete_before_round_zero_and_then_asks_one_item(self) -> None:
        onboarding = (PROPOSAL_AGENT / "references/onboarding.md").read_text(
            encoding="utf-8"
        ).lower()

        self.assertIn("all onboarding information", onboarding)
        self.assertIn("before beginning the round 0 questions", onboarding)
        self.assertIn("ask only one item at a time", onboarding)

    def test_proposal_contract_requires_real_asset_availability(self) -> None:
        research = RESEARCH.read_text(encoding="utf-8").lower()

        self.assertIn("required assets", research)
        self.assertIn("concrete existing delivery", research)
        self.assertIn("operator will pre-provision", research)

    def test_research_contract_keeps_frontier_evidence_non_blocking(self) -> None:
        research = RESEARCH.read_text(encoding="utf-8").lower()
        frontier = research.split("## frontier evidence", 1)[1].split("\n## ", 1)[0]

        self.assertIn("public expertise evidence", research)
        self.assertIn("rolling six-month window", frontier)
        self.assertIn("preference", frontier)
        self.assertIn("x topic activity", frontier)
        self.assertNotIn("at least three", frontier)
        self.assertNotIn("two independent", frontier)
        self.assertNotIn("hard gate", frontier)

    def test_rubric_keeps_expertise_gate_and_non_blocking_frontier_review(self) -> None:
        rubric = RUBRIC.read_text(encoding="utf-8").lower()

        self.assertIn("contributor expertise alignment", rubric)
        self.assertIn("nine proposal gates", rubric)
        self.assertIn("current frontier relevance", rubric)
        self.assertIn("frontier evidence is non-blocking", rubric)
        self.assertNotIn("### 2. frontier activity", rubric)
        self.assertNotIn("at least three", rubric)
        self.assertNotIn("two independent", rubric)
        self.assertIn("rolling six-month", rubric)
        self.assertIn("web search", rubric)
        self.assertNotIn("require human review", rubric)
        self.assertNotIn("strong reject", rubric)
        self.assertIn("decision: reject | pass", rubric)
        self.assertNotIn("## layer 2:", rubric)
        self.assertNotIn("decision: reject | accept", rubric)
        self.assertIn("| gate | status | evidence |", rubric)
        hard_gate_table = rubric.split("hard gate review:", 1)[1]
        self.assertNotIn("| frontier activity |", hard_gate_table)

    def test_round_six_preflights_all_task_generation_contract_areas(self) -> None:
        skill = " ".join(SKILL.read_text(encoding="utf-8").lower().split())

        self.assertIn("simulate handing the complete proposal directly", skill)
        self.assertIn("harbor-task-agent", skill)
        for area in (
            "research question",
            "baseline",
            "evaluation or reward",
            "action space",
            "data boundary",
            "network boundary",
            "compute contract",
        ):
            self.assertIn(area, skill)
        self.assertIn("route the gap back to its owning round", skill)
        self.assertIn("must not render or write the proposal", skill)

    def test_template_carries_task_generation_defaults_in_existing_fields(self) -> None:
        template = " ".join(TEMPLATE.read_text(encoding="utf-8").lower().split())

        for required in (
            "candidate-producing compute runs in work",
            "the deliverable and everything it needs live in workdir",
            "candidate-only",
            "solution materializes the traceable baseline without training or evaluation",
            "candidate-invalid artifacts are unscored",
            "web search separately from each external service",
            "additional-data access",
            "concrete existing delivery/access interface",
        ):
            self.assertIn(required, template)

    def test_reference_rubric_rejects_failed_task_generation_readiness(self) -> None:
        rubric = " ".join(RUBRIC.read_text(encoding="utf-8").lower().split())

        self.assertIn("### 9. task-generation readiness", rubric)
        self.assertIn("all nine gates", rubric)
        self.assertIn("task-generation readiness | pass / fail", rubric)
        self.assertIn("a task-generation readiness failure forces `reject`", rubric)

    def test_proposal_table_starts_with_the_task_intake_rows(self) -> None:
        template = TEMPLATE.read_text(encoding="utf-8")
        rows = [line for line in template.splitlines() if line.startswith("| ")]

        self.assertEqual(rows[0], "| Section | Field | Proposal |")
        self.assertTrue(rows[2].startswith("| Task Type | Domain | ["), rows[2])
        self.assertTrue(
            rows[3].startswith("| Task Type | Involves model training | ["), rows[3]
        )
        self.assertTrue(rows[4].startswith("| Contributor | Full name |"), rows[4])

    def test_row_preservation_names_the_exact_task_intake_rows(self) -> None:
        skill = SKILL.read_text(encoding="utf-8")
        preservation = skill.split("Preserve the single `Section | Field | Proposal` review table", 1)[1]
        preservation = preservation.split("Keep each logical field", 1)[0]

        self.assertIn("The first two rows record the task-intake answers", preservation)
        self.assertIn("`| Task Type | Domain | <ID> |`", preservation)
        self.assertIn("`AI4AI` or `AI4Sci`", preservation)
        self.assertIn("`| Task Type | Involves model training | Yes |`", preservation)
        self.assertIn("`| Task Type | Involves model training | No |`", preservation)
        self.assertIn("no other text or formatting", preservation)

    def test_task_intake_precedes_round_zero_and_orientation(self) -> None:
        skill = SKILL.read_text(encoding="utf-8")
        intake = " ".join(
            skill.split("## Task intake\n", 1)[1].split("\n## ", 1)[0].split()
        )
        onboarding = (PROPOSAL_AGENT / "references/onboarding.md").read_text(
            encoding="utf-8"
        )

        self.assertLess(skill.index("## Task intake"), skill.index("## Round 0"))
        self.assertIn("do not ask them again", intake)
        self.assertIn("`../task-intake/SKILL.md`", intake)
        self.assertIn("`references/task-types.md`", intake)
        self.assertIn("one at a time", intake)
        self.assertIn("only when its routes lead to `proposal-agent`", intake)
        self.assertIn("comes before the Round 0 references", intake)
        self.assertIn("after the two task-intake answers are settled", onboarding)

    def test_proposal_agent_has_no_human_review_route(self) -> None:
        skill = SKILL.read_text(encoding="utf-8").lower()
        research = RESEARCH.read_text(encoding="utf-8").lower()

        self.assertNotIn("human review", skill)
        self.assertNotIn("human review", research)

    def test_proposal_agent_session_helper_exposes_the_complete_local_lifecycle(self) -> None:
        self.assertTrue(SESSION_HELPER.is_file())

        lifecycle = subprocess.run(
            [sys.executable, str(SESSION_HELPER), "--help"],
            check=False,
            capture_output=True,
            text=True,
        )

        self.assertEqual(lifecycle.returncode, 0, lifecycle.stderr)
        for command in ("discussion", "upload"):
            self.assertIn(command, lifecycle.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
