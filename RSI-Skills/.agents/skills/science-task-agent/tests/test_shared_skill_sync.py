"""Behavioral checks at the Science/shared-Skills boundary; no live execution."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import subprocess
import sys

import pytest

SKILLS = Path(__file__).resolve().parents[2]


def load_script(skill, name):
    path = SKILLS / skill / 'scripts' / name
    spec = importlib.util.spec_from_file_location('sync_' + skill.replace('-', '_') + name.replace('.', '_'), path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_preflight_image_tag_accepts_uppercase_directory(tmp_path):
    preflight = load_script('harbor-task-validator', 'preflight_task.py')
    task = tmp_path / 'ScienceTask'
    (task / 'environment').mkdir(parents=True)
    (task / 'environment/Dockerfile').write_text('FROM python:3.12-slim\n')
    assert preflight.default_image_tag(task).startswith('rsi-preflight-sciencetask:')


@pytest.mark.parametrize('skill', ['rsi-task-runner', 'cluster-rsi-task-runner', 'cluster-harbor-task-validator'])
def test_sandbox_policy_required_without_exposing_credentials(tmp_path, skill):
    (tmp_path / 'task.toml').write_text('[metadata.rsi_harness.sandbox]\nversion = 1\n')
    script = SKILLS / skill / 'scripts/check_runtime_env.py'
    missing = subprocess.run([sys.executable, str(script), str(tmp_path), '--json'], capture_output=True, text=True)
    assert missing.returncode == 2
    assert 'sandbox_policy' in json.loads(missing.stdout)
    policy = tmp_path / 'operator-policy.toml'
    policy.write_text('# reviewed policy; semantic validation belongs to compiler\n')
    supplied = subprocess.run([sys.executable, str(script), str(tmp_path), '--json', '--sandbox-policy', str(policy)], capture_output=True, text=True)
    assert supplied.returncode == 0, supplied.stdout + supplied.stderr


def test_general_task_does_not_require_submission_cap(tmp_path):
    validator_module = load_script('harbor-task-agent', 'validate_task.py')
    task = tmp_path / 'task'
    task.mkdir()
    (task / 'README.md').write_text('rsi-harness run /task --primary-reward reward --score-direction maximize\n')
    validator = validator_module.Validator(task)
    validator._readme()
    assert 'README_MAX_SUBMISSIONS' not in {f.code for f in validator.findings}
    (task / 'README.md').write_text('rsi-harness run /task --primary-reward reward --score-direction maximize --max-submissions 0\n')
    validator = validator_module.Validator(task)
    validator._readme()
    assert 'README_MAX_SUBMISSIONS' in {f.code for f in validator.findings}


@pytest.mark.parametrize('skill', ['cluster-rsi-task-runner', 'cluster-harbor-task-validator'])
@pytest.mark.parametrize('model', ['gpt-6-sol', 'gpt-6-astra'])
def test_science_judge_auth_is_separate_from_work(tmp_path, monkeypatch, skill, model):
    monkeypatch.syspath_prepend(str(SKILLS / skill / 'scripts'))
    planner = load_script(skill, 'preflight_task.py')
    config = {'metadata': {'rsi_harness': {'verifier': {
        'model_access': True, 'judge_model': model, 'judge_model_effort': 'medium'}}}}
    missing = planner.judge_auth_plan(config, 'claude-code', None, None, None)
    assert missing['blocking']
    assert missing['status'] == 'missing-independent-auth'
    assert missing['model'] == model
    lending = planner.judge_auth_plan(config, 'codex', None, None, None)
    assert lending['status'] == 'verify-codex-lending'
    assert lending['blocking']  # offline planning is not credential verification
    monkeypatch.setenv('SCIENCE_JUDGE_KEY', 'synthetic-secret-never-in-output')
    api = planner.judge_auth_plan(config, 'claude-code', 'api', 'SCIENCE_JUDGE_KEY', None)
    assert api['flags'] == ['--judge-llm-auth', 'api', '--judge-llm-api-key-env', 'SCIENCE_JUDGE_KEY']
    assert api['model'] == model and api['effort'] == 'medium'
    assert 'synthetic-secret-never-in-output' not in json.dumps(api)
    login = planner.judge_auth_plan(config, 'claude-code', 'codex-login', None, str(tmp_path))
    assert login['flags'] == ['--judge-llm-auth', 'codex-login', '--judge-llm-codex-home', str(tmp_path.resolve())]
    with pytest.raises(ValueError):
        planner.judge_auth_plan(config, 'claude-code', None, 'SCIENCE_JUDGE_KEY', None)
    args = planner.parse_args([str(tmp_path), '--harness-root', str(tmp_path), '--cluster', 'slurm', '--json',
                               '--judge-llm-auth', 'api', '--disable-stop-hook'])
    assert args.disable_stop_hook and args.judge_llm_auth == 'api'
    default = planner.parse_args([str(tmp_path), '--harness-root', str(tmp_path), '--cluster', 'slurm', '--json'])
    assert not default.disable_stop_hook
