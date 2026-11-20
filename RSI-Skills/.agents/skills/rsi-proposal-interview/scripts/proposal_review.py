"""Portable Science review response contract; no model or publication I/O.

Structural validation does not verify scientific judgments or authorize a task.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

POLICY_VERSION = "science-proposal-review/4"
GATE_TITLES = {
    "contributor_alignment": "Contributor identity and relevant expertise",
    "scientific_target": "Scientific question and research freedom",
    "research_sources": "Starting materials and reference comparisons",
    "method_adequacy": "Methods and strength of evidence",
    "substantive_verification": "Evaluation and result semantics",
    "integrity_boundary": "Independent verification and evaluation integrity",
    "data_network_boundaries": "Data and network permissions",
    "generation_readiness": "Consistent and feasible task handoff"
}
GATES = tuple(GATE_TITLES)


def response_schema():
    def obj(properties):
        return dict(type="object", properties=properties, required=list(properties), additionalProperties=False)

    def string(minimum=1):
        return dict(type="string", minLength=minimum)

    gate = obj(dict(passes={"type": "boolean"}, evidence=string(), gap=string(0)))
    return obj(dict(
        policy_version={"type": "string", "enum": [POLICY_VERSION]},
        decision={"type": "string", "enum": ["Pass", "Reject"]},
        summary=string(), gates=obj({name: gate for name in GATES}),
        sources={"type": "array", "items": string()},
        followups={"type": "array", "items": obj(dict(
            stage={"type": "string", "enum": ["task", "validation", "observation"]},
            action=string(), reason=string(),
        ))},
    ))


def _object(value, keys):
    if not isinstance(value, dict) or set(value) != set(keys):
        raise ValueError("invalid Science review fields")


def _text(value, *, empty=False):
    if not isinstance(value, str) or (not empty and not value.strip()):
        raise ValueError("invalid Science review evidence")


def validate_result(result):
    _object(result, response_schema()["required"])
    if result["policy_version"] != POLICY_VERSION:
        raise ValueError("unsupported Science review policy version")
    if result["decision"] not in ("Pass", "Reject"):
        raise ValueError("invalid Science review decision")
    _text(result["summary"])
    gates = result["gates"]
    _object(gates, GATES)
    for gate in gates.values():
        _object(gate, ("passes", "evidence", "gap"))
        if type(gate["passes"]) is not bool:
            raise ValueError("Science gate passes must be boolean")
        _text(gate["evidence"])
        _text(gate["gap"], empty=True)
        if gate["passes"] and gate["gap"].strip():
            raise ValueError("passing gate cannot have an unresolved gap")
        if not gate["passes"] and not gate["gap"].strip():
            raise ValueError("failed gate requires a concrete gap")
    expected = "Pass" if all(g["passes"] for g in gates.values()) else "Reject"
    if result["decision"] != expected:
        raise ValueError("decision contradicts Science gates")
    if not isinstance(result["sources"], list):
        raise ValueError("invalid Science review sources")
    for source in result["sources"]:
        _text(source)
    if not isinstance(result["followups"], list):
        raise ValueError("invalid Science review followups")
    for followup in result["followups"]:
        _object(followup, ("stage", "action", "reason"))
        if followup["stage"] not in ("task", "validation", "observation"):
            raise ValueError("invalid followup stage")
        _text(followup["action"])
        _text(followup["reason"])
    return result


def unique_object(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("duplicate proposal review result field")
        value[key] = item
    return value


def load_result(path):
    return validate_result(json.loads(Path(path).read_text(encoding="utf-8"),
                                      object_pairs_hook=unique_object))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("result", nargs="?", type=Path)
    parser.add_argument("--schema", action="store_true")
    args = parser.parse_args()
    if args.schema and args.result is None:
        print(json.dumps(response_schema(), indent=2))
    elif args.result is not None and not args.schema:
        result = load_result(args.result)
        print(f"Response structure valid: {result['decision']} ({POLICY_VERSION}); not an approval.")
    else:
        parser.error("supply a result file or --schema")


if __name__ == "__main__":
    main()
