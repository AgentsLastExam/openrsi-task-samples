"""Run the portable contract tests shipped with the Science interview Skill."""
import importlib.util
from pathlib import Path

_path = Path(__file__).resolve().parents[1] / '.agents/skills/rsi-proposal-interview/tests/test_proposal_review.py'
_spec = importlib.util.spec_from_file_location('portable_science_review_tests', _path)
_module = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_module)
ResponseContractTest = _module.ResponseContractTest
