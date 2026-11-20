"""Benchmark contract -> General validator, no model scoring library."""
from __future__ import annotations
import copy
import importlib.util
import json
import math
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

SKILL = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('metric_benchmark_validator', SKILL / 'scripts/validate_task.py')
validator = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = validator
spec.loader.exec_module(validator)


def make_task(tmp_path, direction='minimize'):
    task = tmp_path / 'representative-task'
    shutil.copytree(SKILL / 'tests/fixtures/representative-task', task)
    config = task / 'task.toml'
    config.write_text(config.read_text().replace('category = "ML"\nsubcategory = "Training"',
        'category = "Science"\nsubcategory = "Physics"\nscience_track = "benchmark"'))
    readme = task / 'README.md'
    readme.write_text(readme.read_text().replace('--score-direction maximize', f'--score-direction {direction}'))
    template = SKILL.parent / 'rsi-proposal-interview/references/schema/benchmark-proposal.template.md'
    proposal = template.read_text().replace('<minimize or maximize>', direction)
    (task/'tests/proposal.md').write_text(proposal)
    return task, proposal


def codes(task):
    v = validator.Validator(task)
    findings = v.validate()
    return {f.code for f in findings if f.severity == 'ERROR'}, v


@pytest.mark.parametrize('direction', ['maximize', 'minimize'])
def test_general_checks_and_metric_profile(tmp_path, direction):
    task, _ = make_task(tmp_path, direction)
    errors, v = codes(task)
    assert not errors, v.findings
    assert v.profile == 'benchmark' and v.public_science_report is None
    assert v.science_report['score_direction'] == direction
    assert v.superseded == []
    # Real General structural errors must not be hidden by Science routing.
    (task / 'tests/test.sh').unlink()
    assert codes(task)[0]


@pytest.mark.parametrize('change,expected', [
    ('direction', 'BENCHMARK_PROPOSAL'), ('run_direction', 'BENCHMARK_SCORE_DIRECTION'),
    ('missing_metric', 'BENCHMARK_PROPOSAL'), ('missing_proposal', 'BENCHMARK_PROPOSAL'),
    ('duplicate', 'BENCHMARK_PROPOSAL'), ('rubric_file', 'BENCHMARK_RUBRIC_RUNTIME'),
    ('yaml_file', 'BENCHMARK_RUBRIC_RUNTIME'), ('model_judge', 'JUDGE_METADATA_NOT_GENERAL'),
    ('work_snapshot', 'BENCHMARK_JUDGE'),
])
def test_reject_inconsistent_metric_proposal(tmp_path, change, expected):
    task, proposal = make_task(tmp_path)
    if change == 'direction': proposal = proposal.replace('| Score direction | minimize |', '| Score direction | largest |')
    if change == 'missing_metric': proposal = proposal.replace('| Reward or score definition |', '| Not a metric |')
    if change == 'duplicate': proposal += '\n| Evaluation | Score direction | maximize |\n'
    (task/'tests/proposal.md').write_text(proposal)
    if change == 'missing_proposal': (task/'tests/proposal.md').unlink()
    if change == 'rubric_file': (task/'tests/rubrics.json').write_text('{}')
    if change == 'yaml_file': (task/'tests/science-contract.yaml').write_text('{}')
    if change == 'run_direction':
        p=task/'README.md';p.write_text(p.read_text().replace('--score-direction minimize','--score-direction maximize'))
    if change in ('model_judge','work_snapshot'):
        p=task/'task.toml'; extra='model_access = true' if change == 'model_judge' else 'clean_image = false'
        p.write_text(p.read_text().replace('[metadata.rsi_harness.verifier]', '[metadata.rsi_harness.verifier]\n'+extra))
    assert expected in codes(task)[0]


def test_source_proposal_is_bound(tmp_path):
    task, proposal = make_task(tmp_path)
    source = tmp_path / 'approved.md'
    source.write_bytes((task/'tests/proposal.md').read_bytes())
    assert not [f for f in validator.Validator(task, source_proposal=source).validate() if f.severity=='ERROR']
    (task/'tests/proposal.md').write_text(proposal + '\nUnauthorized addition\n')
    assert 'BENCHMARK_SOURCE_PROPOSAL' in {f.code for f in validator.Validator(task, source_proposal=source).validate()}


def test_report_accepted_by_science_controller(tmp_path):
    from automation.discussion_task.cli import _science_validation_report, InvalidInput
    task, _ = make_task(tmp_path)
    run = subprocess.run([sys.executable, str(SKILL/'scripts/validate_task.py'), str(task), '--json'],capture_output=True,text=True)
    assert run.returncode == 0, run.stdout + run.stderr
    payload=json.loads(run.stdout)
    assert _science_validation_report(payload)['ok']
    for key,value in [('score_direction',None),('proposal_sha256',None),('profile','public')]:
        mutated=copy.deepcopy(payload); mutated['science'][key]=value
        with pytest.raises(InvalidInput): _science_validation_report(mutated)


def test_approved_benchmark_routes_through_authoritative_bot_validator(tmp_path):
    from automation.discussion_task.pipeline import materialize
    from automation.discussion_task.cli import _science_validation_report
    from automation.discussion_task.science_intake import contract_is_valid
    from automation.discussion_task.pipeline import contract_text
    task, _ = make_task(tmp_path)
    approved = (task/'tests/proposal.md').read_text()
    proposal = tmp_path/'proposal.md'
    proposal.write_text(approved)
    assert contract_is_valid(approved, contract_text)
    skills = SKILL.parent
    # Switching inputs removes a stale extracted Discovery contract.
    (tmp_path/'science-contract.yaml').write_text('stale')
    assert materialize(proposal, tmp_path, skills)['skill'] == 'science-task-agent'
    assert not (tmp_path/'science-contract.yaml').exists()
    pipeline = skills.parents[1]/'automation/discussion_task/pipeline.py'
    command = [sys.executable, str(pipeline), 'validate', str(task), '--proposal', str(proposal), '--json']
    result = subprocess.run(command, capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert _science_validation_report(json.loads(result.stdout))['profile'] == 'benchmark'
    (task/'tests/proposal.md').write_text(approved + '# unauthorized change\n')
    rejected = subprocess.run(command, capture_output=True, text=True)
    assert rejected.returncode == 1
    assert 'BENCHMARK_SOURCE_PROPOSAL' in {f['code'] for f in json.loads(rejected.stdout)['findings']}


def test_general_review_documents_are_not_a_rubric_runtime(tmp_path):
    task, _ = make_task(tmp_path)
    # Filenames alone do not turn ordinary evaluator documentation into LLM scoring.
    for name in ('reviewer.md', 'review.schema.json', 'integrity.schema.json'):
        (task/'tests'/name).write_text('{}')
    assert not codes(task)[0]


def test_benchmark_general_fields_match_upstream():
    import re
    general=(SKILL.parent/'proposal-agent/references/proposal-template.md').read_text()
    benchmark=(SKILL.parent/'rsi-proposal-interview/references/schema/benchmark-proposal.template.md').read_text()
    fields=lambda text: set(re.findall(r'^\| ([^|]+) \| ([^|]+) \|', text, re.M))
    assert fields(benchmark) - fields(general) == {('Science','Track'),('Evaluation','Score direction')}
    assert fields(general) <= fields(benchmark)


@pytest.mark.parametrize('change', ['duplicate', 'yaml', 'training', 'domain', 'missing_direction'])
def test_benchmark_admission_rejects_ambiguous_format(tmp_path, change):
    from automation.discussion_task.science_intake import contract_is_valid
    from automation.discussion_task.intake_routing import contract_text
    _, body=make_task(tmp_path)
    if change=='duplicate': body += '\n| Evaluation | Score direction | maximize |\n'
    if change=='yaml': body += '\n```yaml\nschema_version: rsi-science-contract/0.8-draft\n```\n'
    if change=='training': body=body.replace('| Involves model training | No |','| Involves model training | Yes |')
    if change=='domain': body=body.replace('| Domain | AI4Sci |','| Domain | AI4AI |')
    if change=='missing_direction': body=body.replace('| Score direction | minimize |','| Not direction | minimize |')
    assert not contract_is_valid(body, contract_text)


def test_quoted_metadata_does_not_route_general():
    from automation.discussion_task.intake_routing import parse_intake
    for body in ['```md\n| Science | Track | benchmark |\n```', '> | Science | Track | benchmark |']:
        assert parse_intake(body).pipeline == 'general'
    # Unrelated repeated comparison table keys must not affect General routing.
    assert parse_intake('| Comparison | test | a |\n| Comparison | test | b |').pipeline == 'general'


@pytest.mark.parametrize('replacement', ['checker', 'scientific_discovery', ''])
def test_generated_task_cannot_change_approved_benchmark_profile(tmp_path, replacement):
    task, _ = make_task(tmp_path)
    source=tmp_path/'approved.md';source.write_bytes((task/'tests/proposal.md').read_bytes())
    config=task/'task.toml'
    config.write_text(config.read_text().replace('science_track = "benchmark"',f'science_track = "{replacement}"'))
    assert 'BENCHMARK_TRACK' in {f.code for f in validator.Validator(task,source_proposal=source).validate()}


def test_benchmark_validator_does_not_require_general_skill(tmp_path):
    task, _ = make_task(tmp_path)
    installed = tmp_path / 'installed'
    for name in ('science-task-agent', 'task-validation', 'task-intake'):
        shutil.copytree(SKILL.parent / name, installed / name,
                        ignore=shutil.ignore_patterns('__pycache__'))
    assert not (installed/'harbor-task-agent').exists()
    result = subprocess.run([sys.executable, '-B', str(installed/'science-task-agent/scripts/validate_task.py'),
                             str(task), '--json'], capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    payload = json.loads(result.stdout)
    assert payload['profile'] == 'benchmark'
    assert payload['superseded'] == []
