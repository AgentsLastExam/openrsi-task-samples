"""Science intake tests must run with Skills alone, without an Index Draft ref."""
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]


def test_standard_ci_always_includes_skills_intake_tests_without_a_companion_branch():
    raw = (ROOT / '.github/workflows/discussion-automation-checks.yml').read_text()
    workflow = yaml.load(raw, Loader=yaml.BaseLoader)
    assert workflow['permissions'] == {'contents': 'read'}
    assert 'central_intake_ref' not in raw
    assert 'RSI_CENTRAL_INTAKE_CHECKOUT' not in raw
    assert 'secrets.' not in raw
    steps = workflow['jobs']['test']['steps']
    test = next(step for step in steps if step.get('name') ==
                'Test automation, publication assembly, and cross-repository dispatch')
    assert 'pytest automation/tests -q' in test['run']
    # General controller/Harness regression coverage still reads public Index main.
    public = next(step for step in steps if step.get('name') == 'Checkout source automation')
    assert public['with']['repository'] == 'OpenRSI-Foundation/OpenRSI-Index'
    assert 'ref' not in public['with']
    assert public['with']['persist-credentials'] == 'false'


def test_intake_import_needs_no_external_checkout(monkeypatch):
    monkeypatch.delenv('RSI_PUBLIC_CHECKOUT', raising=False)
    monkeypatch.delenv('RSI_CENTRAL_INTAKE_CHECKOUT', raising=False)
    from automation.discussion_task import science_intake

    assert Path(science_intake.__file__).resolve().is_relative_to(ROOT)
    assert science_intake.SOURCE == 'OpenRSI-Foundation/OpenRSI-X'
