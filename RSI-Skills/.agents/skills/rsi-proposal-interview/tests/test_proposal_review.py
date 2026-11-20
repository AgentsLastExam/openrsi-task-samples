"""Offline response-contract tests, not model calibration or scientific validation."""
import copy
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("proposal_review", ROOT / "scripts/proposal_review.py")
REVIEW = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(REVIEW)


def accepted():
    return {
        "policy_version": REVIEW.POLICY_VERSION,
        "decision": "Pass", "summary": "Synthetic response; no science has been reviewed.",
        "gates": {name: {"passes": True, "evidence": "Fixture evidence.", "gap": ""} for name in REVIEW.GATES},
        "sources": [], "followups": [],
    }


class ResponseContractTest(unittest.TestCase):
    def test_exported_schema_matches_executable_contract(self):
        schema = json.loads((ROOT / "references/proposal-review.schema.json").read_text())
        self.assertEqual(schema, REVIEW.response_schema())

    def test_each_gate_blocks_pass_and_requires_a_concrete_correction(self):
        for name in REVIEW.GATES:
            with self.subTest(gate=name):
                value = accepted()
                value["gates"][name].update(passes=False, gap="Resolve the material gap.")
                with self.assertRaisesRegex(ValueError, "contradicts"):
                    REVIEW.validate_result(value)
                value["decision"] = "Reject"
                self.assertIs(REVIEW.validate_result(value), value)
                value["gates"][name]["gap"] = ""
                with self.assertRaisesRegex(ValueError, "concrete gap"):
                    REVIEW.validate_result(value)

    def test_eight_gate_policy_rejects_old_twelve_gate_response(self):
        self.assertEqual(REVIEW.POLICY_VERSION, "science-proposal-review/4")
        self.assertEqual(len(REVIEW.GATES), 8)
        value = accepted()
        value["policy_version"] = "science-proposal-review/2"
        with self.assertRaisesRegex(ValueError, "policy version"):
            REVIEW.validate_result(value)
        value = accepted()
        for name in ("reference_comparison", "research_action_space", "evidence_strength", "evidence_access"):
            value["gates"][name] = dict(passes=True, evidence="Old gate.", gap="")
        with self.assertRaisesRegex(ValueError, "fields"):
            REVIEW.validate_result(value)

    def test_merged_requirements_still_block_pass(self):
        cases = (
            ("scientific_target", "A theorem is significant but its domain is undefined."),
            ("scientific_target", "The candidate may alter the acceptance rules."),
            ("research_sources", "The comparison lacks the necessary matched reference."),
            ("method_adequacy", "The conclusion exceeds the strength of numerical evidence."),
            ("substantive_verification", "A supported negative has no defined completion outcome."),
            ("integrity_boundary", "No independent check of the submitted certificate is available."),
        )
        for name, gap in cases:
            with self.subTest(gate=name, gap=gap):
                value = accepted()
                value["gates"][name].update(passes=False, gap=gap)
                with self.assertRaisesRegex(ValueError, "contradicts"):
                    REVIEW.validate_result(value)
                value["decision"] = "Reject"
                REVIEW.validate_result(value)

    def test_superseded_fourteen_gate_payload_is_not_accepted(self):
        value = accepted()
        for name in ("scope_premises", "contract_consistency"):
            value["gates"][name] = dict(passes=True, evidence="Old split gate.", gap="")
        with self.assertRaises(ValueError):
            REVIEW.validate_result(value)

    def test_merged_gates_cannot_be_omitted_or_pass_with_unresolved_requirements(self):
        for name, gap in (
            ("generation_readiness", "Implementation is ready but the contract contradicts the proposal."),
            ("scientific_target", "The question has value but its domain is undefined."),
        ):
            with self.subTest(gate=name):
                value = accepted()
                value["gates"].pop(name)
                with self.assertRaises(ValueError):
                    REVIEW.validate_result(value)
                value = accepted()
                value["gates"][name]["gap"] = gap
                with self.assertRaises(ValueError):
                    REVIEW.validate_result(value)
                value["gates"][name]["passes"] = False
                value["decision"] = "Reject"
                REVIEW.validate_result(value)

    def test_ordinary_followups_do_not_override_gate_results(self):
        value = accepted()
        value["followups"] = [
            {"stage": "validation", "action": "Measure CPU time on the chosen host.",
             "reason": "Runtime is unmeasured; the scientific contract is fixed."},
            {"stage": "task", "action": "Implement the stated exact certificate checker.",
             "reason": "The verification procedure is specified but not implemented."},
        ]
        self.assertEqual(REVIEW.validate_result(value)["decision"], "Pass")
        value["gates"]["integrity_boundary"].update(passes=False, gap="Define a missing verification method.")
        with self.assertRaises(ValueError):
            REVIEW.validate_result(value)

    def test_removed_contributor_field_is_invalid(self):
        value = accepted()
        value["contributor_basis"] = "authorized_waiver"
        with self.assertRaises(ValueError):
            REVIEW.validate_result(value)

    def test_unverified_identity_cannot_be_silently_accepted(self):
        value = accepted()
        value["gates"]["contributor_alignment"].update(passes=False, gap="Supply disambiguated expertise evidence.")
        with self.assertRaises(ValueError):
            REVIEW.validate_result(value)
        value["decision"] = "Reject"
        REVIEW.validate_result(value)

    def test_legacy_missing_extra_and_wrongly_typed_fields_are_errors(self):
        mutations = [
            lambda v: v.pop("policy_version"),
            lambda v: v.update(policy_version="science-proposal-review/1"),
            lambda v: v["gates"].pop("method_adequacy"),
            lambda v: v["gates"].update(invented={}),
            lambda v: v["gates"]["method_adequacy"].update(passes=1),
            lambda v: v["gates"]["method_adequacy"].update(passes="N/A"),
            lambda v: v["gates"]["method_adequacy"].update(evidence=" "),
            lambda v: v["gates"]["method_adequacy"].update(gap="Material unresolved issue"),
            lambda v: v.update(followups=[{"stage": "proposal", "action": "Missing target", "reason": "Required"}]),
        ]
        for mutate in mutations:
            value = copy.deepcopy(accepted())
            mutate(value)
            with self.subTest(mutation=mutate), self.assertRaises(ValueError):
                REVIEW.validate_result(value)

    def test_duplicate_fields_and_incomplete_json_never_become_verdicts(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "result.json"
            path.write_text('{"decision":"Reject","decision":"Pass"}')
            with self.assertRaisesRegex(ValueError, "duplicate"):
                REVIEW.load_result(path)
            path.write_text('{"decision":"Pass"')
            with self.assertRaises(json.JSONDecodeError):
                REVIEW.load_result(path)
            path.write_text(json.dumps(accepted()))
            self.assertEqual(REVIEW.load_result(path), accepted())

    def test_long_review_preserves_all_text_without_science_length_caps(self):
        value = accepted()
        value["summary"] = "Summary. " * 8000
        gate = value["gates"][REVIEW.GATES[0]]
        gate.update(passes=False, evidence="Evidence. " * 250,
                    gap="Correction. " * 150)
        value["decision"] = "Reject"
        value["sources"] = ["Reference. " * 150]
        value["followups"] = [dict(stage="validation", action="Action. " * 150,
                                  reason="Reason. " * 150)]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "result.json"
            path.write_text(json.dumps(value))
            self.assertGreater(path.stat().st_size, 64 * 1024)
            self.assertEqual(REVIEW.load_result(path), value)
        self.assertNotIn('"maxLength"', json.dumps(REVIEW.response_schema()))

    def test_many_sources_and_followups_preserve_all_entries(self):
        value = accepted()
        value["sources"] = [f"Source {i}" for i in range(25)]
        value["followups"] = [dict(stage="validation", action=f"Action {i}",
                                  reason=f"Reason {i}") for i in range(15)]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "result.json"
            path.write_text(json.dumps(value))
            self.assertEqual(REVIEW.load_result(path), value)
        self.assertNotIn('"maxItems"', json.dumps(REVIEW.response_schema()))
        for key in ("sources", "followups"):
            broken = copy.deepcopy(value)
            broken[key] = "not a list"
            with self.assertRaises(ValueError):
                REVIEW.validate_result(broken)
        for key, invalid in (("sources", 42), ("followups", {"stage": "unknown"})):
            broken = copy.deepcopy(value)
            broken[key].append(invalid)
            with self.assertRaises(ValueError):
                REVIEW.validate_result(broken)


if __name__ == "__main__":
    unittest.main()
