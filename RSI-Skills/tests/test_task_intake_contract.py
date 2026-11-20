import re
import unittest
from pathlib import Path

ROOT = Path(__file__).parent.parent
SKILLS = ROOT / ".agents/skills"
INTAKE = SKILLS / "task-intake"
SKILL = INTAKE / "SKILL.md"
TASK_TYPES = INTAKE / "references/task-types.md"
PROPOSAL_AGENT = SKILLS / "proposal-agent"
SCIENCE_PROPOSAL = SKILLS / "rsi-proposal-interview"


def normalized(path: Path) -> str:
    return " ".join(path.read_text(encoding="utf-8").lower().split())


def table(markdown: str, heading: str) -> list[list[str]]:
    """Body rows of the first table under a `## heading`."""
    section = markdown.split(f"## {heading}\n", 1)[1].split("\n## ", 1)[0]
    rows = [
        [cell.strip() for cell in line.strip().strip("|").split("|")]
        for line in section.splitlines()
        if line.startswith("|")
    ]
    return rows[2:]


class TaskIntakeContract(unittest.TestCase):
    def setUp(self) -> None:
        self.types = TASK_TYPES.read_text(encoding="utf-8")

    def test_skill_is_a_portable_entry_point_reading_its_task_types(self) -> None:
        skill = SKILL.read_text(encoding="utf-8")

        self.assertRegex(skill, r"(?m)^name: task-intake$")
        self.assertIn("[references/task-types.md](references/task-types.md)", skill)
        self.assertIn("entry point", skill.lower())

    def test_domains_list_ids_labels_and_descriptions(self) -> None:
        domains = table(self.types, "Domains")

        self.assertEqual(
            {row[0]: row[2] for row in domains},
            {"AI4AI": "general task", "AI4Sci": "science task"},
        )
        for row in domains:
            self.assertEqual(len(row), 4, row)
            self.assertTrue(all(row), row)

    def test_routes_cover_every_domain_and_training_answer(self) -> None:
        domains = {row[0] for row in table(self.types, "Domains")}
        routes = {(row[0], row[1]): row[2] for row in table(self.types, "Routes")}

        self.assertEqual(
            set(routes), {(domain, answer) for domain in domains for answer in ("Yes", "No")}
        )
        self.assertEqual(
            routes,
            {
                ("AI4AI", "Yes"): "proposal-agent",
                ("AI4AI", "No"): "proposal-agent",
                ("AI4Sci", "Yes"): "proposal-agent",
                ("AI4Sci", "No"): "rsi-proposal-interview",
            },
        )
        for skill in set(routes.values()):
            self.assertTrue((SKILLS / skill / "SKILL.md").is_file(), skill)

    def test_recorded_rows_use_the_exact_table_format(self) -> None:
        self.assertIn("| Task Type | Domain | <ID> |", self.types)
        self.assertIn("| Task Type | Involves model training | <Yes or No> |", self.types)
        self.assertIn("| Task Type | Domain | AI4Sci |", self.types)
        self.assertIn("| Task Type | Involves model training | No |", self.types)
        self.assertIn("first two rows", self.types)

    def test_questions_are_asked_one_at_a_time_in_order(self) -> None:
        skill = SKILL.read_text(encoding="utf-8")
        body = normalized(SKILL)

        self.assertLess(
            skill.index("## Question 1: domain"), skill.index("## Question 2: model training")
        )
        self.assertIn("ask exactly one question per response", body)
        self.assertIn("do not infer either answer", body)
        self.assertIn("never add a domain", body)
        self.assertIn("record only yes or no", body)

    def test_unavailable_route_stops_without_falling_back(self) -> None:
        body = normalized(SKILL)

        self.assertIn("same skills collection", body)
        self.assertIn("this route is not available yet", body)
        self.assertIn("do not fall back to another proposal skill", body)
        self.assertIn("create a discussion", body)

    def test_hand_off_passes_both_answers_to_every_proposal_skill(self) -> None:
        skill = SKILL.read_text(encoding="utf-8")

        self.assertIn(
            "Task intake: Domain = <ID>; Involves model training = <Yes or No>", skill
        )
        self.assertIn("`proposal-agent` and `rsi-proposal-interview` alike", skill)
        self.assertIn("does not ask these questions again", skill)
        self.assertIn("this same session", skill)

    def test_skills_never_apply_discussion_labels(self) -> None:
        body = " ".join(self.types.lower().split())

        self.assertIn("skills never apply labels themselves", body)
        self.assertIn("the domain row alone decides the discussion label", body)

    def test_adding_a_domain_is_one_entry_plus_its_routes(self) -> None:
        section = self.types.split("## Adding a domain\n", 1)[1]

        self.assertIn("one row to the Domains table", section)
        self.assertIn("its own Discussion label", section)
        self.assertIn("its own next skill", section)
        # A new destination needs matching automation, not a General fallback.
        flat = " ".join(section.split())
        self.assertIn("**Pipeline:**", flat)
        self.assertIn("next skill is not `proposal-agent` needs its own entry", flat)

    def test_routes_bind_each_answer_pair_to_its_publication_destination(self) -> None:
        routes = {
            (row[0], row[1]): tuple(row[2:])
            for row in table(self.types, "Routes")
        }
        general = (
            "proposal-agent", "OpenRSI-Foundation/OpenRSI-Index", "Task Ideas"
        )
        self.assertEqual(routes, {
            ("AI4AI", "Yes"): general,
            ("AI4AI", "No"): general,
            ("AI4Sci", "Yes"): general,
            ("AI4Sci", "No"): (
                "rsi-proposal-interview", "OpenRSI-Foundation/OpenRSI-X", "Ideas"
            ),
        })
        # Label ownership is a domain mapping: training does not relabel Science.
        labels = {row[0]: row[2] for row in table(self.types, "Domains")}
        self.assertEqual(
            {pair: labels[pair[0]] for pair in routes},
            {
                ("AI4AI", "Yes"): "general task",
                ("AI4AI", "No"): "general task",
                ("AI4Sci", "Yes"): "science task",
                ("AI4Sci", "No"): "science task",
            },
        )

    def test_both_proposal_templates_start_with_the_routing_envelope(self) -> None:
        templates = {
            PROPOSAL_AGENT: "references/proposal-template.md",
            SCIENCE_PROPOSAL: "references/schema/proposal.template.md",
        }
        for skill, relative in templates.items():
            with self.subTest(skill=skill.name):
                template = (skill / relative).read_text(encoding="utf-8")
                rows = [
                    [cell.strip() for cell in line.strip().strip("|").split("|")]
                    for line in template.splitlines() if line.startswith("| ")
                ]
                self.assertEqual(rows[0], ["Section", "Field", "Proposal"])
                self.assertEqual(rows[2][:2], ["Task Type", "Domain"])
                self.assertEqual(rows[3][:2], ["Task Type", "Involves model training"])
                self.assertTrue(re.search(
                    r"\.\./task-intake/SKILL\.md",
                    (skill / "SKILL.md").read_text(encoding="utf-8"),
                ))
                if skill == SCIENCE_PROPOSAL:
                    self.assertEqual(rows[2][2], "AI4Sci")
                    self.assertEqual(rows[3][2], "No")
                    # The single proposal embeds the six-block contract rather
                    # than repeating its fields in six Markdown sections.
                    import yaml
                    contract = yaml.safe_load((skill / "references/schema/science-contract.template.yaml").read_text())
                    blocks = {"target", "research_contract", "verification_contract",
                              "decision_and_feedback", "prior_results", "execution"}
                    self.assertEqual(set(contract) - {"schema_version", "task_id", "science_track", "launch_ready"}, blocks)
                    self.assertIn("exactly one complete YAML block", template)
                    self.assertLess(template.index("| Task Type |"), template.index("## Task specification"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
