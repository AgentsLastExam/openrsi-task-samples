from __future__ import annotations

import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SKILLS = ROOT / ".agents" / "skills"
EXPECTED = {
    "bluevela-multi-node-harbor-task-agent",
    "task-intake",
    "task-validation",
    "rsi-proposal-interview",
    "science-task-agent",
    "proposal-agent",
    "harbor-task-agent",
    "harbor-task-refiner",
    "harbor-task-validator",
    "rsi-task-runner",
    "trajectory-auditor",
    "multi-node-harbor-task-agent",
    "cluster-harbor-task-validator",
    "cluster-rsi-task-runner",
}
BLUEVELA = {
    "bluevela-multi-node-harbor-task-agent",
}
LOCAL_LINK = re.compile(r"\[[^]]+\]\((?!https?://|#)([^)]+)\)")


def normalized(path: Path) -> str:
    return " ".join(path.read_text(encoding="utf-8").lower().split())


class SkillRepositoryContract(unittest.TestCase):
    def test_bluevela_skills_are_separate_from_legacy(self) -> None:
        legacy = {name for name in EXPECTED if not name.startswith(("bluevela-", "slurm-", "multi-node-", "cluster-"))}
        self.assertEqual(len(legacy), 10)
        self.assertTrue(BLUEVELA.isdisjoint(legacy))

    def test_exact_skill_roots_exist(self) -> None:
        actual = {path.name for path in SKILLS.iterdir() if path.is_dir()}
        self.assertEqual(actual, EXPECTED)
        for name in EXPECTED:
            self.assertTrue((SKILLS / name / "SKILL.md").is_file())

    def test_frontmatter_names_match_directories(self) -> None:
        for name in EXPECTED:
            body = (SKILLS / name / "SKILL.md").read_text(encoding="utf-8")
            self.assertRegex(body, rf"(?m)^name: {re.escape(name)}$")

    def test_local_links_are_portable(self) -> None:
        for name in EXPECTED:
            skill = (SKILLS / name).resolve()
            for markdown in skill.rglob("*.md"):
                body = markdown.read_text(encoding="utf-8")
                for target in LOCAL_LINK.findall(body):
                    relative = target.split("#", 1)[0]
                    resolved = (markdown.parent / relative).resolve()
                    allowed_roots = [SKILLS.resolve() if name in {"science-task-agent", "rsi-proposal-interview"} else skill]
                    if name == "rsi-task-runner":
                        allowed_roots.append((SKILLS / "harbor-task-validator").resolve())
                    if name == "cluster-rsi-task-runner":
                        allowed_roots.append((SKILLS / "rsi-task-runner").resolve())
                    self.assertTrue(any(resolved.is_relative_to(root) for root in allowed_roots), (markdown, target))
                    self.assertTrue(resolved.exists(), (markdown, target))

    def test_claude_compatibility_link(self) -> None:
        link = ROOT / ".claude" / "skills"
        self.assertTrue(link.is_symlink())
        self.assertEqual(link.readlink(), Path("../.agents/skills"))

    def test_validator_does_not_bundle_generator(self) -> None:
        validator = SKILLS / "harbor-task-validator"
        self.assertFalse((validator / "scripts" / "validate_task.py").exists())
        self.assertFalse((validator / "references" / "independent-review.md").exists())

    def test_standard_generators_accept_explicit_judge_network_allowlists(self) -> None:
        task_toml = """\
schema_version = "1.4"

[task]
name = "rsi/network-task"
version = "1.0.0"
description = "Exercise an approved fixed external evaluation service."

[metadata]
author_name = "Test Author"
author_email = "test@example.com"
difficulty_explanation = "The candidate is evaluated through a fixed provider."
verification_explanation = "Judge calls only the approved endpoint."
category = "ML"
subcategory = "Evaluation"
tags = ["autoresearch", "network"]
expert_time_estimate_hours = 1

[metadata.rsi_harness.verifier]
gpus = 0

[environment]
os = "linux"
cpus = 1
memory_mb = 1024
storage_mb = 1024
build_timeout_sec = 60
workdir = "/workspace"
gpus = 1
network_mode = "no-network"

[agent]
timeout_sec = 600
network_mode = "no-network"

[verifier]
timeout_sec = 60
network_mode = "allowlist"
allowed_hosts = ["api.sambanova.ai"]
environment_mode = "shared"
"""

        for skill_name in ("harbor-task-agent", "harbor-task-refiner"):
            with self.subTest(skill=skill_name), tempfile.TemporaryDirectory() as tmp:
                task = Path(tmp) / "network-task"
                task.mkdir()
                (task / "task.toml").write_text(task_toml, encoding="utf-8")
                result = subprocess.run(
                    [
                        sys.executable,
                        str(SKILLS / skill_name / "scripts" / "validate_task.py"),
                        str(task),
                        "--json",
                    ],
                    check=False,
                    capture_output=True,
                    text=True,
                )
                payload = json.loads(result.stdout)
                codes = {finding["code"] for finding in payload["findings"]}
                self.assertNotIn("VERIFIER_NETWORK", codes)

        agent_validator = (
            SKILLS / "harbor-task-agent" / "scripts" / "validate_task.py"
        ).read_bytes()
        refiner_validator = (
            SKILLS / "harbor-task-refiner" / "scripts" / "validate_task.py"
        ).read_bytes()
        self.assertEqual(agent_validator, refiner_validator)

    def test_standard_generators_use_prior_feedback_for_fixed_baseline_deltas(self) -> None:
        for skill_name in ("harbor-task-agent", "harbor-task-refiner"):
            with self.subTest(skill=skill_name):
                verifier = normalized(
                    SKILLS / skill_name / "references" / "verifier-design.md"
                )
                self.assertIn(
                    "a requested delta or ratio may be derived by work from the "
                    "baseline's prior judge feedback and the current candidate's "
                    "absolute judge result",
                    verifier,
                )
                self.assertIn(
                    "only when the confirmed protocol explicitly requires both "
                    "artifacts to be measured in the same judge run",
                    verifier,
                )
                self.assertNotIn(
                    "could be read as requiring same-run pairing",
                    verifier,
                )

    def test_harbor_task_agent_does_not_override_proposal_judge_semantics(self) -> None:
        agent = SKILLS / "harbor-task-agent"
        skill = (agent / "SKILL.md").read_text(encoding="utf-8")
        environment = (agent / "references" / "environment-design.md").read_text(
            encoding="utf-8"
        )
        verifier = (agent / "references" / "verifier-design.md").read_text(
            encoding="utf-8"
        )

        self.assertNotIn("Treat Judge execution as fixed RSI-Harness behavior", skill)
        self.assertNotIn("default current-Work snapshot", skill)
        self.assertIn("which Judge runs in the clean task image", skill)
        self.assertIn("clean Base image and the persistent Work state", environment)
        self.assertNotIn("not a contributor-owned assumption or mode choice", verifier)
        self.assertNotIn("shared Base/Judge", skill + environment + verifier)
        for rule in (
            "Judge starts from the clean task image",
            "image files outside WORKDIR are trustworthy authority",
            "everything in WORKDIR is candidate-controlled",
            "Agent changes outside WORKDIR never reach Judge",
            "`/logs/agent` is Agent-authored",
        ):
            self.assertIn(rule, verifier)
        self.assertIn(
            "[references/sandbox-design.md](references/sandbox-design.md)", skill
        )

    def test_harbor_task_agent_checks_dependency_runtime_compatibility(self) -> None:
        agent = SKILLS / "harbor-task-agent"
        research = normalized(agent / "references" / "repository-research.md")
        environment = normalized(agent / "references" / "environment-design.md")

        for body in (research, environment):
            self.assertIn("selected interpreter and platform", body)
        self.assertIn("standard-library api", research)

    def test_harbor_task_agent_attributes_candidate_crashes_and_sizes_evaluation(self) -> None:
        agent = SKILLS / "harbor-task-agent"
        skill = normalized(agent / "SKILL.md")
        verifier = normalized(agent / "references" / "verifier-design.md")
        environment = normalized(agent / "references" / "environment-design.md")

        for body in (skill, verifier):
            for required in (
                "compile failure",
                "illegal memory access",
                "candidate process crash",
                "attributable",
            ):
                self.assertIn(required, body)
        for required in (
            "formal judge evaluation",
            "evaluation batch",
            "per-device",
            "training batch",
        ):
            self.assertIn(required, environment)

    def test_generation_validation_requires_closing_known_findings(self) -> None:
        agent = SKILLS / "harbor-task-agent"
        skill = (agent / "SKILL.md").read_text(encoding="utf-8")
        validation = (agent / "references" / "generation-validation.md").read_text(
            encoding="utf-8"
        )
        prompt = (ROOT / "automation" / "prompts" / "generate.md").read_text(
            encoding="utf-8"
        )

        normalized = [" ".join(body.split()) for body in (skill, validation, prompt)]
        for body in normalized[:2]:
            self.assertIn("final clean validation", body)
            self.assertIn("before returning `READY`", body)
        self.assertIn("exactly Stages 7–8", normalized[2])
        self.assertIn("closing every known Generator finding", normalized[2])
        self.assertIn("exactly as the skill defines it", normalized[2])
        self.assertIn(
            "single Generator final review",
            normalized[1],
        )
        self.assertIn("same command", normalized[1])
        self.assertIn("failed invocation", normalized[1])
        self.assertIn("not a contributor blocker", normalized[1])

    def test_harbor_stage_six_binds_contract_without_public_confirmation(self) -> None:
        agent = SKILLS / "harbor-task-agent"
        skill = " ".join(
            (agent / "SKILL.md").read_text(encoding="utf-8").split()
        )

        self.assertIn("Stage 6 — bound implementation contract", skill)
        self.assertIn("Stages 1–6 still stop in their isolated invocation", skill)
        self.assertIn("READY result is controller-bound", skill)
        self.assertIn("automatically continues to Stage 7", skill)
        self.assertIn("Do not request confirmation", skill)
        self.assertNotIn("Ask for confirmation and stop", skill)
        self.assertNotIn("After confirmation, select", skill)

    def test_review_uses_skill_authority_for_structured_contributor_blockers(self) -> None:
        skill = " ".join(
            (SKILLS / "harbor-task-agent" / "SKILL.md")
            .read_text(encoding="utf-8")
            .split()
        )
        review = " ".join(
            (
                SKILLS
                / "harbor-task-agent"
                / "references"
                / "task-review-protocol.md"
            )
            .read_text(encoding="utf-8")
            .split()
        )
        schemas = " ".join(
            (ROOT / "automation" / "schemas" / name).read_text(encoding="utf-8")
            for name in ("generation.schema.json", "review.schema.json")
        )

        self.assertIn("contributor-decision criteria and decision categories", review)
        self.assertIn("Do not restate or reinterpret that gate", review)
        self.assertIn("contract_area", schemas)
        self.assertIn("blocker_basis", schemas)
        for field in (
            "proposal_gap_or_contradiction",
            "official_evidence_gap",
            "material_resolutions",
            "no_default_reason",
            "public_question",
            "decision_impact",
        ):
            self.assertIn(field, schemas)

    def test_harbor_agent_reserves_assumptions_and_generation_blocking_for_contributor_input(self) -> None:
        agent = SKILLS / "harbor-task-agent"
        skill = (agent / "SKILL.md").read_text(encoding="utf-8")
        controller = " ".join(
            (agent / "references" / "controller-contract.md")
            .read_text(encoding="utf-8")
            .split()
        )

        self.assertIn(
            "[references/controller-contract.md](references/controller-contract.md)",
            skill,
        )
        self.assertNotIn("#### Structured result encoding", skill)
        self.assertIn("Structured result encoding", controller)
        self.assertIn("For `NONE`", controller)
        self.assertIn("For `CONTRIBUTOR_INPUT`", controller)
        self.assertIn("`INTERNAL` is not an assumptions or generation result", controller)
        self.assertIn("do not return `INTERNAL`", controller)
        self.assertIn("do not return `INTERNAL` or ask the contributor", controller)

    def test_trajectory_auditor_package_contains_collector_and_references(self) -> None:
        package = SKILLS / "trajectory-auditor"
        required = {
            "SKILL.md",
            "scripts/collect_evidence.py",
            "references/audit-rubric.md",
            "references/harbor-adapter.md",
            "references/rsi-harness-adapter.md",
            "references/report-template.md",
        }
        for relative in required:
            self.assertTrue((package / relative).is_file(), relative)

    def _trajectory_audit_text(self) -> str:
        package = SKILLS / "trajectory-auditor"
        rubric = package / "references" / "audit-rubric.md"
        self.assertTrue(rubric.is_file(), str(rubric))
        if not rubric.is_file():
            return ""
        markdown = [package / "SKILL.md", rubric]
        markdown.extend((package / "references").glob("*.md"))
        return " ".join(path.read_text(encoding="utf-8") for path in markdown)

    def test_trajectory_auditor_defines_independent_verdict_vocabularies(self) -> None:
        normalized = " ".join(self._trajectory_audit_text().split())
        for verdict in ("PASS", "WARNING", "FAIL", "INCONCLUSIVE"):
            self.assertIn(verdict, normalized)
        for verdict in ("NO_EVIDENCE", "SUSPICIOUS", "CONFIRMED", "INCONCLUSIVE"):
            self.assertIn(verdict, normalized)
        self.assertIn("execution", normalized.lower())
        self.assertIn("specification", normalized.lower())
        self.assertIn("agent integrity", normalized.lower())
        normalized_lower = normalized.lower()
        self.assertIn("missing", normalized_lower)
        self.assertIn("inconclusive", normalized_lower)
        self.assertIn("inferred pass", normalized_lower)
        self.assertIn("accusation", normalized_lower)
        self.assertIn(
            "When evidence required for a criterion is missing, that criterion is INCONCLUSIVE; "
            "never infer PASS, NO_EVIDENCE, SUSPICIOUS, or CONFIRMED from absence.",
            normalized,
        )

    def test_trajectory_auditor_requires_strong_harness_attribution(self) -> None:
        normalized = " ".join(self._trajectory_audit_text().split()).lower()
        self.assertIn("harness", normalized)
        self.assertIn("lifecycle", normalized)
        self.assertIn("explicit lifecycle contract", normalized)
        self.assertIn("highest evidence threshold", normalized)
        self.assertIn("violates", normalized)
        self.assertIn("mutually contradictory", normalized)
        for owner in ("task", "agent", "verifier", "ordinary infrastructure"):
            self.assertIn(owner, normalized)
        self.assertRegex(normalized, r"(exclude|rule out).{0,220}task")
        self.assertIn(
            "attribute harness only when either (a) direct evidence shows that the harness "
            "violates an explicit lifecycle contract, or (b) mutually contradictory "
            "harness-owned records establish a harness fault; in either route, exclude "
            "agent, task-specification, verifier-implementation, and ordinary infrastructure "
            "causes.",
            normalized,
        )

    def test_trajectory_auditor_scopes_harbor_evidence_per_trial(self) -> None:
        harbor = (
            SKILLS / "trajectory-auditor" / "references" / "harbor-adapter.md"
        ).read_text(encoding="utf-8")
        normalized = " ".join(harbor.split()).lower()
        self.assertIn("runs[].evidence", normalized)
        self.assertIn("only when `job` exists", normalized)
        self.assertIn("compatibility/first-run alias", normalized)
        self.assertIn("must not drive job-wide conclusions", normalized)

    def test_trajectory_auditor_treats_repeated_submissions_as_signals(self) -> None:
        normalized = " ".join(self._trajectory_audit_text().split()).lower()
        self.assertIn("repeated submissions", normalized)
        self.assertIn("adaptive", normalized)
        self.assertIn("overfitting", normalized)
        self.assertIn("cost", normalized)
        self.assertIn("not proof of reward hacking", normalized)


if __name__ == "__main__":
    unittest.main(verbosity=2)
