from __future__ import annotations

import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RUBRIC = ROOT / "rubrics/task-proposal.md"
INTERNAL_RUBRIC = (
    ROOT
    / ".agents"
    / "skills"
    / "proposal-agent"
    / "references"
    / "task-proposal-rubric.md"
)


class DiscussionRubricContract(unittest.TestCase):
    def test_hosted_rubric_is_the_canonical_internal_skill_copy(self) -> None:
        readme = (ROOT / "README.md").read_text(encoding="utf-8")

        self.assertEqual(RUBRIC.read_bytes(), INTERNAL_RUBRIC.read_bytes())
        self.assertIn("canonical source", readme)
        self.assertIn("must remain byte-identical", readme)

    def test_keeps_expertise_gate_and_non_blocking_frontier_review(self) -> None:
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

    def test_prefers_artifacts_but_allows_justified_fixed_protocol_retraining(
        self,
    ) -> None:
        rubric = RUBRIC.read_text(encoding="utf-8").lower()
        normalized_rubric = " ".join(rubric.split())

        self.assertIn("evaluation run", rubric)
        self.assertIn("do not require baseline retraining", rubric)
        self.assertIn("fixed repeat counts", rubric)
        self.assertIn("prefer direct evaluation", rubric)
        self.assertIn("evaluation-time retraining under a fixed protocol", rubric)
        self.assertIn("why direct evaluation cannot answer", rubric)
        self.assertIn("follow the contributor's scientifically coherent choice", rubric)
        self.assertIn("do not fail this gate merely because", rubric)
        self.assertIn("evaluator-owned source code", rubric)
        self.assertIn("run budget, metric capture", rubric)
        self.assertIn(
            "matched baseline/candidate execution under the same evaluator-owned protocol",
            normalized_rubric,
        )
        self.assertIn(
            "except the declared candidate-versus-baseline treatment",
            normalized_rubric,
        )
        self.assertIn("retries, and resampling as declared runs", rubric)
        self.assertIn("candidate control or fabricated outputs", rubric)
        self.assertNotIn("must not rerun the candidate's training recipe", rubric)
        self.assertIn("separate hidden final split", rubric)
        self.assertIn("optional, not preferred", rubric)
        self.assertIn("significantly exceeds the normal reference", rubric)

    def test_requires_task_generation_inputs_and_current_harness(self) -> None:
        rubric = RUBRIC.read_text(encoding="utf-8").lower()

        self.assertIn("contributor-provided email", rubric)
        self.assertIn("clean task image", rubric)
        self.assertIn("managed-sandbox grant", rubric)
        self.assertIn("future or unsupported harness capability", rubric)
        self.assertIn("concrete existing delivery", rubric)
        self.assertIn("operator will pre-provision", rubric)

    def test_rejects_multi_node_and_over_eight_gpu_lanes_but_allows_compatible_models(self) -> None:
        rubric = RUBRIC.read_text(encoding="utf-8").lower()
        normalized_rubric = " ".join(rubric.split())

        self.assertIn("single physical node", normalized_rubric)
        self.assertIn("multi-node", rubric)
        self.assertIn("fails this gate", rubric)
        self.assertIn("more than 8 gpus", rubric)
        self.assertIn("h100 is the budgeting reference", rubric)
        self.assertIn("compatible a100, b100, or other gpus", rubric)
        self.assertNotIn("h100-equivalent", rubric)

    def test_requires_exact_budget_and_candidate_failure_semantics(self) -> None:
        rubric = RUBRIC.read_text(encoding="utf-8").lower()

        self.assertIn("replacement", rubric)
        self.assertIn("resampling", rubric)
        self.assertIn("candidate-invalid", rubric)
        self.assertIn("unscored", rubric)

    def test_task_generation_readiness_is_the_ninth_rejecting_gate(self) -> None:
        rubric = " ".join(RUBRIC.read_text(encoding="utf-8").lower().split())

        self.assertIn("### 9. task-generation readiness", rubric)
        self.assertIn("all nine gates", rubric)
        self.assertIn("task-generation readiness | pass / fail", rubric)
        self.assertIn("a task-generation readiness failure forces `reject`", rubric)
        for area in (
            "research question",
            "baseline",
            "evaluation or reward",
            "action space",
            "data boundary",
            "network boundary",
            "compute contract",
        ):
            self.assertIn(area, rubric)


if __name__ == "__main__":
    unittest.main(verbosity=2)
